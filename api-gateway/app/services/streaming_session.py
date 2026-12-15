"""Streaming session management, backpressure, and incremental result aggregation for WebSocket audio."""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core.concurrency import concurrency_manager
from app.core.config import settings
from app.orchestration.analysis_orchestrator import AnalysisOrchestrator
from app.services.audio_window_buffer import AudioWindow, AudioWindowBuffer
from app.services.cfic_client import cfic_client

logger = logging.getLogger("streaming_session")


class MaxSessionsExceededError(Exception):
    """Raised when concurrent WebSocket sessions reach ws_max_concurrent_sessions."""


@dataclass
class StreamingSession:
    """Isolated state for a single WebSocket audio streaming session."""

    session_id: str
    request_id: str
    buffer: AudioWindowBuffer
    queue: asyncio.Queue[Optional[AudioWindow]]
    created_at: float = field(default_factory=time.perf_counter)
    last_activity_at: float = field(default_factory=time.perf_counter)
    processing_state: str = "initialized"
    completed: bool = False
    end_received: bool = False
    chunk_responses: List[Dict[str, Any]] = field(default_factory=list)
    segment_predictions: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def touch(self) -> None:
        self.last_activity_at = time.perf_counter()


class StreamingSessionManager:
    """Manages concurrent WebSocket streaming sessions with strict isolation."""

    def __init__(self) -> None:
        self._sessions: Dict[str, StreamingSession] = {}
        self._lock = asyncio.Lock()

    async def create_session(
        self,
        session_id: str,
        sample_rate: int,
        channels: int,
        audio_format: str,
        window_duration: float,
    ) -> StreamingSession:
        async with self._lock:
            if len(self._sessions) >= settings.ws_max_concurrent_sessions:
                raise MaxSessionsExceededError("Maximum concurrent WebSocket sessions reached.")
            if session_id in self._sessions:
                raise ValueError(f"Duplicate session_id '{session_id}' is already active.")

            buffer = AudioWindowBuffer(
                sample_rate=sample_rate,
                channels=channels,
                audio_format=audio_format,
                window_duration_seconds=window_duration,
                max_buffer_bytes=settings.ws_max_buffer_bytes,
                max_audio_duration_seconds=settings.ws_max_audio_duration_seconds,
                pad_partial_window=False,
            )
            session = StreamingSession(
                session_id=session_id,
                request_id=str(uuid.uuid4()),
                buffer=buffer,
                queue=asyncio.Queue(maxsize=settings.ws_queue_maxsize),
            )
            self._sessions[session_id] = session
            return session

    async def remove_session(self, session_id: str) -> None:
        async with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                session.buffer.clear()

    def active_count(self) -> int:
        return len(self._sessions)


session_manager = StreamingSessionManager()


async def run_window_inference(
    session: StreamingSession,
    window: AudioWindow,
    cloud_client: Any = None,
) -> Dict[str, Any]:
    """Send a single 5-second WAV window to the existing Cloud Inference Orchestrator."""
    client = cloud_client or cfic_client
    t0 = time.perf_counter()
    async with concurrency_manager.acquire_slot():
        resp = await client.run_inference(
            audio=window.wav_bytes,
            filename=f"{session.session_id}_w{window.window_index}.wav",
            content_type="audio/wav",
            request_id=session.request_id,
            chunk_index=window.window_index,
            timestamp_start_s=window.start_seconds,
            timestamp_end_s=window.end_seconds,
        )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    spoof = resp.get("spoof") or {}
    raw_label = str(spoof.get("label") or resp.get("final_outcome") or "inconclusive").lower()
    confidence = float(spoof.get("confidence", 0.0))

    segment_entry = {
        "window_index": window.window_index,
        "start": window.start_seconds,
        "end": window.end_seconds,
        "valid_duration": window.valid_duration_seconds,
        "is_partial": window.is_partial,
        "result": raw_label,
        "confidence": confidence,
        "lid": resp.get("lid"),
        "asr": resp.get("asr"),
        "rias": resp.get("rias"),
        "inference_latency_ms": latency_ms,
    }

    session.chunk_responses.append(resp)
    session.segment_predictions.append(segment_entry)

    logger.info(
        "ws_window_processed",
        extra={
            "session_id": session.session_id,
            "window_index": window.window_index,
            "audio_duration_s": window.valid_duration_seconds,
            "inference_latency_ms": latency_ms,
            "queue_depth": session.queue.qsize(),
            "result": raw_label,
        },
    )
    return segment_entry


def _deduplicate_segments(
    segments: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[str]]:
    """Sort segments by window_index, deduplicate indices, and surface any label conflicts."""
    by_index: Dict[int, Dict[str, Any]] = {}
    conflicts: List[str] = []
    for seg in segments:
        idx = int(seg.get("window_index", 0))
        if idx not in by_index:
            by_index[idx] = dict(seg)
            continue

        existing = by_index[idx]
        prev_res = str(existing.get("result", "")).upper()
        new_res = str(seg.get("result", "")).upper()
        if prev_res != new_res:
            conflicts.append(f"Conflicting predictions for window {idx}: {prev_res} vs {new_res}")
            existing["conflict"] = True
            if new_res in ("FAKE", "SPOOF") and prev_res not in ("FAKE", "SPOOF"):
                chosen = dict(seg)
                chosen["conflict"] = True
                by_index[idx] = chosen
            elif prev_res not in ("FAKE", "SPOOF"):
                existing["result"] = "inconclusive"
        elif float(seg.get("confidence", 0.0)) > float(existing.get("confidence", 0.0)):
            chosen = dict(seg)
            if existing.get("conflict"):
                chosen["conflict"] = True
            by_index[idx] = chosen

    ordered = [by_index[k] for k in sorted(by_index.keys())]
    return ordered, conflicts


def _deduplicate_chunks(chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sort cloud responses by chunk_index and apply conservative conflict resolution."""
    by_index: Dict[int, Dict[str, Any]] = {}
    for chunk in chunks:
        idx = int(chunk.get("chunk_index", 0))
        if idx not in by_index:
            by_index[idx] = dict(chunk)
            continue

        existing = by_index[idx]
        prev_pred = str((existing.get("spoof") or {}).get("prediction") or "").upper()
        new_pred = str((chunk.get("spoof") or {}).get("prediction") or "").upper()
        if prev_pred != new_pred:
            if new_pred == "FAKE" and prev_pred != "FAKE":
                by_index[idx] = dict(chunk)
            elif prev_pred != "FAKE":
                downgraded = dict(existing)
                spoof_copy = dict(downgraded.get("spoof") or {})
                spoof_copy["prediction"] = "INCONCLUSIVE"
                downgraded["spoof"] = spoof_copy
                by_index[idx] = downgraded
    return [by_index[k] for k in sorted(by_index.keys())]


def build_completion_payload(session: StreamingSession) -> Dict[str, Any]:
    """Aggregate all window predictions using the existing AnalysisOrchestrator logic."""
    actual_duration = session.buffer.total_received_duration_seconds
    total_ms = round((time.perf_counter() - session.created_at) * 1000.0, 2)
    failed_count = len(session.errors)

    ordered_chunks = _deduplicate_chunks(session.chunk_responses)
    ordered_segments, conflicts = _deduplicate_segments(session.segment_predictions)

    if not ordered_chunks:
        return {
            "type": "completed",
            "session_id": session.session_id,
            "prediction_id": session.request_id,
            "global_result": "inconclusive",
            "global_confidence": 0.0,
            "actual_audio_duration": actual_duration,
            "windows_processed": 0,
            "segments": [],
            "processing_metadata": {
                "total_processing_ms": total_ms,
                "status": "all_windows_failed" if failed_count > 0 else "empty_stream",
                "failed_windows": failed_count,
            },
        }

    orchestrator = AnalysisOrchestrator()
    aggregated = orchestrator._aggregate_cloud_responses(
        req_id=session.request_id,
        chunk_responses=ordered_chunks,
        pipeline_start=session.created_at,
    )

    if aggregated.final_outcome.value == "FAKE":
        fake_confs = [
            s["confidence"]
            for s in ordered_segments
            if str(s.get("result", "")).upper() in ("FAKE", "SPOOF")
            and isinstance(s.get("confidence"), (int, float))
        ]
        global_conf = round(max(fake_confs) if fake_confs else 0.0, 4)
    else:
        confidences = [
            s["confidence"]
            for s in ordered_segments
            if isinstance(s.get("confidence"), (int, float))
        ]
        global_conf = round(max(confidences) if confidences else 0.0, 4)

    processing_metadata: Dict[str, Any] = {
        "total_processing_ms": total_ms,
        "status": "partial_success" if failed_count > 0 else "completed",
        "failed_windows": failed_count,
        "pella_status": aggregated.pella_status,
        "rias_risk_status": aggregated.rias_risk_status,
        "latency_ms": aggregated.latency_ms,
    }
    if conflicts:
        processing_metadata["conflicts"] = conflicts

    return {
        "type": "completed",
        "session_id": session.session_id,
        "prediction_id": aggregated.request_id,
        "global_result": aggregated.final_outcome.value,
        "global_confidence": global_conf,
        "risk_level": aggregated.rias_risk_level.value if aggregated.rias_risk_level else None,
        "actual_audio_duration": actual_duration,
        "windows_processed": len(ordered_segments),
        "segments": ordered_segments,
        "processing_metadata": processing_metadata,
    }
