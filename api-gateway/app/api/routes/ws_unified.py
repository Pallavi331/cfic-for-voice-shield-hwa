"""Unified WebSocket Secure (WSS) endpoint (/ws/analyze) with three operating modes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import io
import json
import logging
import tempfile
import time
import uuid
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional, Set

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.concurrency import concurrency_manager
from app.core.config import settings
from app.core.security import extract_ws_api_key, validate_api_key
from app.services.deepfake_report import build_deepfake_report
from app.services.audio_decoder import AudioDecodeError, audio_decoder
from app.services.audio_window_buffer import (
    SUPPORTED_SAMPLE_RATES,
    AudioBufferError,
    AudioWindow,
    AudioWindowBuffer,
)
from app.services.deepfake_service import deepfake_service
from app.services.risk_assessment_service import risk_assessment_service

logger = logging.getLogger("cfic.ws_unified")


def _log_ws_event(level: str, event: str, **fields: Any) -> None:
    """Emit structured JSON observability log without secrets or raw audio."""
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "event": event,
        **fields,
    }
    msg = json.dumps(payload, default=str)
    if level == "ERROR":
        logger.error(msg)
    elif level == "WARNING":
        logger.warning(msg)
    else:
        logger.info(msg)

logger = logging.getLogger("ws_unified")
router = APIRouter()

OperatingMode = Literal["deepfake_detection", "risk_assessment", "combined"]
VALID_MODES: Set[str] = {"deepfake_detection", "risk_assessment", "combined"}
VALID_AUDIO_FORMATS: Set[str] = {"pcm_s16le", "wav", "mp3", "flac", "ogg"}

_active_sessions: Dict[str, "UnifiedWSSession"] = {}
_sessions_lock = asyncio.Lock()


@dataclass
class UnifiedWSSession:
    """Isolated per-connection state for /ws/analyze."""

    session_id: str
    request_id: str
    mode: OperatingMode
    sample_rate: int = 16000
    channels: int = 1
    audio_format: str = "pcm_s16le"
    language: str = "auto"
    chunk_duration_ms: int = 1000
    chunk_count: int = 0
    total_bytes: int = 0
    end_received: bool = False
    emit_incremental_events: bool = True
    window_buffer: Optional[AudioWindowBuffer] = None
    window_queue: Optional[asyncio.Queue[Optional[AudioWindow]]] = None
    segment_predictions: list[Dict[str, Any]] = field(default_factory=list)
    failed_windows: list[Dict[str, Any]] = field(default_factory=list)
    spool: tempfile.SpooledTemporaryFile = field(
        default_factory=lambda: tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    )

    def append_chunk(self, chunk: bytes, write_spool: bool = True) -> None:
        if write_spool:
            self.spool.write(chunk)
        self.chunk_count += 1
        self.total_bytes += len(chunk)

    def read_all(self) -> bytes:
        self.spool.seek(0)
        return self.spool.read()

    def close(self) -> None:
        if self.window_buffer is not None:
            self.window_buffer.clear()
        try:
            self.spool.close()
        except Exception:
            pass


async def _send_json_safe(websocket: WebSocket, payload: Dict[str, Any]) -> bool:
    """Send JSON over WebSocket, returning False if the connection is already closed."""
    try:
        await websocket.send_json(payload)
        return True
    except Exception:
        return False


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int, channels: int) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes in a standard WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _prepare_canonical_wav(session: UnifiedWSSession, raw_bytes: bytes) -> bytes:
    """Convert assembled session audio into canonical WAV bytes for downstream services."""
    if session.audio_format == "pcm_s16le":
        return _pcm_to_wav(raw_bytes, session.sample_rate, session.channels)
    canonical = audio_decoder.decode_to_canonical(raw_bytes)
    return canonical.wav_bytes


async def _run_deepfake_pipeline(canonical_wav: bytes, request_id: str) -> Dict[str, Any]:
    """Execute PellaV2 deepfake detection service."""
    result = await deepfake_service.detect(
        audio=canonical_wav,
        filename="audio.wav",
        content_type="audio/wav",
        request_id=request_id,
    )
    return result.model_dump() if hasattr(result, "model_dump") else dict(result)


async def _run_risk_pipeline(canonical_wav: bytes, request_id: str) -> Dict[str, Any]:
    """Execute conversational risk assessment service."""
    result = await risk_assessment_service.assess_audio(
        audio=canonical_wav,
        filename="audio.wav",
        content_type="audio/wav",
        request_id=request_id,
    )
    return result.model_dump() if hasattr(result, "model_dump") else dict(result)


async def _unified_window_worker(websocket: WebSocket, session: UnifiedWSSession) -> None:
    """Background worker consuming 5s PCM windows and streaming incremental deepfake predictions."""
    assert session.window_queue is not None
    assert session.window_buffer is not None
    try:
        while True:
            window = await session.window_queue.get()
            if window is None:
                session.window_queue.task_done()
                break

            try:
                _log_ws_event("INFO", "WINDOW_WORKER_STARTED", session_id=session.session_id, window_index=window.window_index)
                async with concurrency_manager.acquire_slot():
                    _log_ws_event("INFO", "WINDOW_CONCURRENCY_SLOT_ACQUIRED", session_id=session.session_id, window_index=window.window_index)
                    _log_ws_event("INFO", "PELLAV2_REQUEST_SENT", session_id=session.session_id, window_index=window.window_index, byte_count=len(window.wav_bytes))
                    t0 = time.perf_counter()
                    data = await asyncio.wait_for(
                        _run_deepfake_pipeline(window.wav_bytes, session.request_id),
                        timeout=settings.ws_processing_timeout_seconds,
                    )
                    inf_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    _log_ws_event("INFO", "PELLAV2_INFERENCE_COMPLETED", session_id=session.session_id, window_index=window.window_index, latency_ms=inf_ms, label=data.get("label", "INCONCLUSIVE"), confidence=float(data.get("confidence", 0.0)))
                segment = {
                    "window_index": window.window_index,
                    "start": window.start_seconds,
                    "end": window.end_seconds,
                    "valid_duration": window.valid_duration_seconds,
                    "is_partial": window.is_partial,
                    "result": data.get("label", "INCONCLUSIVE"),
                    "confidence": float(data.get("confidence", 0.0)),
                    "is_deepfake": bool(data.get("is_deepfake", False)),
                }
                session.segment_predictions.append(segment)
                if session.emit_incremental_events:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "prediction",
                            "session_id": session.session_id,
                            "window_index": segment["window_index"],
                            "start": segment["start"],
                            "end": segment["end"],
                            "valid_duration": segment["valid_duration"],
                            "is_partial": segment["is_partial"],
                            "result": segment["result"],
                            "confidence": segment["confidence"],
                            "is_deepfake": segment["is_deepfake"],
                        },
                    )
                    _log_ws_event("INFO", "PREDICTION_EMITTED", session_id=session.session_id, window_index=segment["window_index"], label=segment["result"], confidence=segment["confidence"], is_deepfake=segment["is_deepfake"])
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "progress",
                            "session_id": session.session_id,
                            "windows_completed": len(session.segment_predictions),
                            "failed_windows": len(session.failed_windows),
                            "received_duration": session.window_buffer.total_received_duration_seconds,
                            "queue_depth": session.window_queue.qsize(),
                        },
                    )
                    _log_ws_event("INFO", "WS_PROGRESS_EMITTED", session_id=session.session_id, windows_completed=len(session.segment_predictions), failed_windows=len(session.failed_windows))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_msg = f"Window {window.window_index} inference failed: {exc}"
                session.failed_windows.append(
                    {"window_index": window.window_index, "error": str(exc)}
                )
                logger.error(
                    "ws_unified_window_error",
                    extra={
                        "session_id": session.session_id,
                        "window_index": window.window_index,
                        "error": str(exc),
                    },
                )
                if session.emit_incremental_events:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "session_id": session.session_id,
                            "window_index": window.window_index,
                            "error_code": "INFERENCE_ERROR",
                            "detail": err_msg,
                        },
                    )
            finally:
                session.window_queue.task_done()
    except asyncio.CancelledError:
        logger.info("ws_unified_worker_cancelled", extra={"session_id": session.session_id})
        raise


def _aggregate_deepfake_segments(session: UnifiedWSSession) -> tuple[Dict[str, Any], bool]:
    """Aggregate incremental window predictions into the final deepfake_detection result."""
    if not session.segment_predictions:
        failed_payload: Dict[str, Any] = {
            "status": "failed",
            "error": "Deepfake detection failed.",
        }
        if session.failed_windows:
            failed_payload["failed_windows"] = len(session.failed_windows)
        return failed_payload, False

    by_index: Dict[int, Dict[str, Any]] = {}
    conflicts: list[str] = []
    for seg in session.segment_predictions:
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
            if seg.get("is_deepfake") and not existing.get("is_deepfake"):
                chosen = dict(seg)
                chosen["conflict"] = True
                by_index[idx] = chosen
            elif not existing.get("is_deepfake"):
                existing["result"] = "INCONCLUSIVE"
        elif float(seg.get("confidence", 0.0)) > float(existing.get("confidence", 0.0)):
            chosen = dict(seg)
            if existing.get("conflict"):
                chosen["conflict"] = True
            by_index[idx] = chosen

    ordered_segments = [by_index[k] for k in sorted(by_index.keys())]
    data = build_deepfake_report(
        segment_results=ordered_segments,
        audio_metadata={
            "window_duration_seconds": float(settings.ws_default_window_duration_seconds),
            "sample_rate": session.sample_rate,
            "channels": session.channels,
            "audio_format": session.audio_format,
        },
        failed_segments=session.failed_windows,
        conflicts=conflicts or None,
    )
    return {"status": "completed", "data": data}, True


@router.websocket("/ws/analyze")
async def unified_websocket_analyze(websocket: WebSocket) -> None:
    """Unified WebSocket endpoint supporting deepfake_detection, risk_assessment, and combined modes."""
    _log_ws_event("INFO", "WS_CONNECTION_RECEIVED", endpoint="/ws/analyze")
    api_key = extract_ws_api_key(websocket)
    if not validate_api_key(api_key):
        _log_ws_event("WARNING", "WS_AUTH_FAILED", endpoint="/ws/analyze", reason="missing_or_invalid_header")
        await websocket.close(code=1008)
        return
    _log_ws_event("INFO", "WS_AUTH_SUCCESS", endpoint="/ws/analyze")

    async with _sessions_lock:
        if len(_active_sessions) >= settings.ws_max_concurrent_sessions:
            await websocket.close(code=1013)
            return

    await websocket.accept()
    _log_ws_event("INFO", "WS_CONNECTION_ACCEPTED", endpoint="/ws/analyze")

    session: Optional[UnifiedWSSession] = None
    worker_task: Optional[asyncio.Task[None]] = None

    try:
        # Step 2: Mode Selection (start message)
        try:
            init_raw = await asyncio.wait_for(
                websocket.receive_text(),
                timeout=settings.ws_idle_timeout_seconds,
            )
        except asyncio.TimeoutError:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "IDLE_TIMEOUT",
                    "detail": "Timed out waiting for start message.",
                },
            )
            await websocket.close(code=1008)
            return

        try:
            init_msg = json.loads(init_raw)
        except json.JSONDecodeError:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "MALFORMED_JSON",
                    "detail": "Initialization message must be valid JSON.",
                },
            )
            await websocket.close(code=1003)
            return

        if not isinstance(init_msg, dict) or init_msg.get("type") != "start":
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_START",
                    "detail": "First message must have type='start'.",
                },
            )
            await websocket.close(code=1003)
            return

        mode = init_msg.get("mode")
        if not mode or not isinstance(mode, str) or mode not in VALID_MODES:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_MODE",
                    "detail": f"Mode must be one of: {', '.join(sorted(VALID_MODES))}.",
                },
            )
            await websocket.close(code=1003)
            return

        config = init_msg.get("config") or {}
        if not isinstance(config, dict):
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_CONFIG",
                    "detail": "config must be a JSON object.",
                },
            )
            await websocket.close(code=1003)
            return

        try:
            sample_rate = int(config.get("sample_rate", 16000))
            channels = int(config.get("channels", 1))
            chunk_duration_ms = int(config.get("chunk_duration_ms", 1000))
        except (TypeError, ValueError):
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_CONFIG",
                    "detail": "sample_rate, channels, and chunk_duration_ms must be integers.",
                },
            )
            await websocket.close(code=1003)
            return

        audio_format = str(config.get("audio_format", "pcm_s16le")).lower()
        language = str(config.get("language", "auto"))

        if not (8000 <= sample_rate <= 48000) or (
            audio_format == "pcm_s16le" and sample_rate not in SUPPORTED_SAMPLE_RATES
        ):
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_SAMPLE_RATE",
                    "detail": (
                        f"Unsupported sample_rate {sample_rate} for pcm_s16le. Supported: {sorted(SUPPORTED_SAMPLE_RATES)}"
                        if audio_format == "pcm_s16le"
                        else "sample_rate must be between 8000 and 48000 Hz."
                    ),
                },
            )
            await websocket.close(code=1003)
            return

        if channels not in (1, 2):
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_CHANNELS",
                    "detail": "channels must be 1 or 2.",
                },
            )
            await websocket.close(code=1003)
            return

        if chunk_duration_ms <= 0:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_CONFIG",
                    "detail": "chunk_duration_ms must be positive.",
                },
            )
            await websocket.close(code=1003)
            return

        if audio_format not in VALID_AUDIO_FORMATS:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "UNSUPPORTED_AUDIO_FORMAT",
                    "detail": f"audio_format must be one of: {', '.join(sorted(VALID_AUDIO_FORMATS))}.",
                },
            )
            await websocket.close(code=1003)
            return

        session_id = str(init_msg.get("session_id") or f"ws_{uuid.uuid4().hex[:12]}")
        request_id = str(uuid.uuid4())

        async with _sessions_lock:
            if session_id in _active_sessions:
                await _send_json_safe(
                    websocket,
                    {
                        "type": "error",
                        "session_id": session_id,
                        "error_code": "DUPLICATE_SESSION",
                        "detail": f"Session '{session_id}' is already active.",
                    },
                )
                await websocket.close(code=1008)
                return

            use_incremental = (
                audio_format == "pcm_s16le"
                and mode in ("deepfake_detection", "combined")
            )
            try:
                window_buffer = (
                    AudioWindowBuffer(
                        sample_rate=sample_rate,
                        channels=channels,
                        audio_format=audio_format,
                        window_duration_seconds=settings.ws_default_window_duration_seconds,
                        max_buffer_bytes=settings.ws_max_buffer_bytes,
                        max_audio_duration_seconds=settings.ws_max_audio_duration_seconds,
                        pad_partial_window=False,
                    )
                    if use_incremental
                    else None
                )
            except AudioBufferError as exc:
                await _send_json_safe(
                    websocket,
                    {
                        "type": "error",
                        "session_id": session_id,
                        "error_code": exc.code,
                        "detail": exc.message,
                    },
                )
                await websocket.close(code=1003)
                return
            window_queue: Optional[asyncio.Queue[Optional[AudioWindow]]] = (
                asyncio.Queue(maxsize=settings.ws_queue_maxsize)
                if use_incremental
                else None
            )

            session = UnifiedWSSession(
                session_id=session_id,
                request_id=request_id,
                mode=mode,  # type: ignore[arg-type]
                sample_rate=sample_rate,
                channels=channels,
                audio_format=audio_format,
                language=language,
                chunk_duration_ms=chunk_duration_ms,
                window_buffer=window_buffer,
                window_queue=window_queue,
            )
            _active_sessions[session_id] = session

        await _send_json_safe(
            websocket,
            {
                "type": "session_started",
                "session_id": session.session_id,
                "mode": session.mode,
                "status": "ready",
            },
        )
        _log_ws_event("INFO", "WS_SESSION_STARTED", session_id=session.session_id, request_id=session.request_id, mode=session.mode, audio_format=session.audio_format, sample_rate=session.sample_rate, channels=session.channels)

        if session.window_queue is not None:
            worker_task = asyncio.create_task(_unified_window_worker(websocket, session))

        # Step 3: Audio Streaming
        while True:
            try:
                message = await asyncio.wait_for(
                    websocket.receive(),
                    timeout=settings.ws_idle_timeout_seconds,
                )
            except asyncio.TimeoutError:
                await _send_json_safe(
                    websocket,
                    {
                        "type": "error",
                        "session_id": session.session_id,
                        "error_code": "IDLE_TIMEOUT",
                        "detail": "Stream idle timeout exceeded.",
                    },
                )
                await websocket.close(code=1008)
                return

            if message.get("type") == "websocket.disconnect":
                break

            if "bytes" in message and message["bytes"] is not None:
                chunk = message["bytes"]
                if len(chunk) == 0:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "session_id": session.session_id,
                            "error_code": "EMPTY_CHUNK",
                            "detail": "Empty binary audio chunk is not allowed.",
                        },
                    )
                    await websocket.close(code=1003)
                    return

                if session.total_bytes + len(chunk) > settings.ws_max_buffer_bytes:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "session_id": session.session_id,
                            "error_code": "PAYLOAD_TOO_LARGE",
                            "detail": f"Audio stream exceeds maximum allowed {settings.ws_max_buffer_bytes} bytes.",
                        },
                    )
                    await websocket.close(code=1009)
                    return

                if session.window_buffer is not None and session.window_queue is not None:
                    try:
                        windows = session.window_buffer.append(chunk)
                    except AudioBufferError as exc:
                        await _send_json_safe(
                            websocket,
                            {
                                "type": "error",
                                "session_id": session.session_id,
                                "error_code": exc.code,
                                "detail": exc.message,
                            },
                        )
                        await websocket.close(code=1009 if exc.code == "BUFFER_LIMIT_EXCEEDED" else 1003)
                        return

                    session.append_chunk(chunk, write_spool=(session.mode != "deepfake_detection"))
                    _log_ws_event("INFO", "WS_AUDIO_FRAME_RECEIVED", session_id=session.session_id, request_id=session.request_id, frame_bytes=len(chunk), total_bytes=session.total_bytes, windows_extracted=len(windows))
                    for w in windows:
                        _log_ws_event("INFO", "AUDIO_WINDOW_EXTRACTED", session_id=session.session_id, request_id=session.request_id, window_index=w.window_index, start=w.start_seconds, end=w.end_seconds, duration_seconds=w.valid_duration_seconds, byte_count=len(w.pcm_bytes), is_partial=w.is_partial)
                        await session.window_queue.put(w)
                        _log_ws_event("INFO", "WINDOW_QUEUE_SUBMITTED", session_id=session.session_id, request_id=session.request_id, window_index=w.window_index, queue_depth=session.window_queue.qsize())
                        await _send_json_safe(
                            websocket,
                            {
                                "type": "window_received",
                                "session_id": session.session_id,
                                "window_index": w.window_index,
                                "start": w.start_seconds,
                                "end": w.end_seconds,
                                "queue_depth": session.window_queue.qsize(),
                            },
                        )
                else:
                    if session.audio_format == "pcm_s16le":
                        max_pcm_bytes = int(
                            round(
                                session.sample_rate
                                * session.channels
                                * 2
                                * settings.ws_max_audio_duration_seconds
                            )
                        )
                        if session.total_bytes + len(chunk) > max_pcm_bytes:
                            await _send_json_safe(
                                websocket,
                                {
                                    "type": "error",
                                    "session_id": session.session_id,
                                    "error_code": "MAX_DURATION_EXCEEDED",
                                    "detail": f"Stream exceeds maximum allowed duration of {settings.ws_max_audio_duration_seconds}s.",
                                },
                            )
                            await websocket.close(code=1009)
                            return
                    session.append_chunk(chunk)

            elif "text" in message and message["text"] is not None:
                try:
                    ctrl = json.loads(message["text"])
                except json.JSONDecodeError:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "session_id": session.session_id,
                            "error_code": "MALFORMED_JSON",
                            "detail": "Control message must be valid JSON.",
                        },
                    )
                    continue

                if isinstance(ctrl, dict) and ctrl.get("type") == "end":
                    if session.end_received:
                        continue
                    session.end_received = True
                    break
                else:
                    detail = (
                        "Duplicate 'start' message is not allowed after session initialization."
                        if isinstance(ctrl, dict) and ctrl.get("type") == "start"
                        else "Unsupported control message."
                    )
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "session_id": session.session_id,
                            "error_code": "INVALID_CONTROL_MESSAGE",
                            "detail": detail,
                        },
                    )
                    continue

        # Step 4: Finalization & Execution
        if not session.end_received:
            return

        if session.total_bytes == 0:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "session_id": session.session_id,
                    "error_code": "EMPTY_AUDIO",
                    "detail": "No audio chunks were received before end of stream.",
                },
            )
            await websocket.close(code=1003)
            return

        if session.audio_format == "pcm_s16le" and session.total_bytes < session.channels * 2:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "session_id": session.session_id,
                    "error_code": "INVALID_PCM_DATA",
                    "detail": (
                        f"PCM stream ({session.total_bytes} bytes) is smaller than "
                        f"one complete sample frame ({session.channels * 2} bytes)."
                    ),
                },
            )
            await websocket.close(code=1003)
            return

        if session.window_buffer is not None and session.window_queue is not None:
            # If no complete 5s window was emitted before end, evaluate the short tail quietly for final_result
            if session.window_buffer.window_index == 0:
                session.emit_incremental_events = False
            tail = session.window_buffer.flush()
            if tail is not None:
                _log_ws_event("INFO", "AUDIO_PARTIAL_WINDOW_FLUSHED", session_id=session.session_id, request_id=session.request_id, window_index=tail.window_index, start=tail.start_seconds, end=tail.end_seconds, duration_seconds=tail.valid_duration_seconds, byte_count=len(tail.pcm_bytes))
                await session.window_queue.put(tail)
                _log_ws_event("INFO", "WINDOW_QUEUE_SUBMITTED", session_id=session.session_id, request_id=session.request_id, window_index=tail.window_index, queue_depth=session.window_queue.qsize())
                if session.emit_incremental_events:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "window_received",
                            "session_id": session.session_id,
                            "window_index": tail.window_index,
                            "start": tail.start_seconds,
                            "end": tail.end_seconds,
                            "is_partial": True,
                            "queue_depth": session.window_queue.qsize(),
                        },
                    )
            await session.window_queue.put(None)
            if worker_task is not None:
                await worker_task

        canonical_wav: Optional[bytes] = None
        if session.mode != "deepfake_detection" or session.window_buffer is None:
            raw_audio = session.read_all()
            try:
                canonical_wav = _prepare_canonical_wav(session, raw_audio)
            except AudioDecodeError as exc:
                await _send_json_safe(
                    websocket,
                    {
                        "type": "error",
                        "session_id": session.session_id,
                        "error_code": exc.code,
                        "detail": exc.message,
                    },
                )
                await websocket.close(code=1003)
                return

        results: Dict[str, Any] = {}

        if session.mode == "deepfake_detection":
            await _send_json_safe(
                websocket,
                {
                    "type": "processing",
                    "session_id": session.session_id,
                    "stage": "deepfake_detection",
                    "status": "running",
                },
            )
            if session.window_buffer is not None:
                df_result, df_ok = _aggregate_deepfake_segments(session)
                results["deepfake_detection"] = df_result
                overall_status = "completed" if df_ok else "failed"
            else:
                assert canonical_wav is not None
                try:
                    async with concurrency_manager.acquire_slot():
                        data = await asyncio.wait_for(
                            _run_deepfake_pipeline(canonical_wav, session.request_id),
                            timeout=settings.ws_processing_timeout_seconds,
                        )
                    results["deepfake_detection"] = {"status": "completed", "data": data}
                    overall_status = "completed"
                except Exception as exc:
                    logger.error("ws_deepfake_failed", extra={"session_id": session.session_id, "error": str(exc)})
                    results["deepfake_detection"] = {"status": "failed", "error": "Deepfake detection failed."}
                    overall_status = "failed"

        elif session.mode == "risk_assessment":
            assert canonical_wav is not None
            await _send_json_safe(
                websocket,
                {
                    "type": "processing",
                    "session_id": session.session_id,
                    "stage": "risk_assessment",
                    "status": "running",
                },
            )
            try:
                async with concurrency_manager.acquire_slot():
                    data = await asyncio.wait_for(
                        _run_risk_pipeline(canonical_wav, session.request_id),
                        timeout=settings.ws_processing_timeout_seconds,
                    )
                results["risk_assessment"] = {"status": "completed", "data": data}
                overall_status = "completed"
            except Exception as exc:
                logger.error("ws_risk_failed", extra={"session_id": session.session_id, "error": str(exc)})
                results["risk_assessment"] = {"status": "failed", "error": "Risk assessment failed."}
                overall_status = "failed"

        else:  # combined
            assert canonical_wav is not None
            await _send_json_safe(
                websocket,
                {
                    "type": "processing",
                    "session_id": session.session_id,
                    "stage": "deepfake_detection",
                    "status": "running",
                },
            )
            await _send_json_safe(
                websocket,
                {
                    "type": "processing",
                    "session_id": session.session_id,
                    "stage": "risk_assessment",
                    "status": "running",
                },
            )
            if session.window_buffer is not None:
                df_result, df_ok = _aggregate_deepfake_segments(session)
                results["deepfake_detection"] = df_result
                try:
                    async with concurrency_manager.acquire_slot():
                        risk_res = await asyncio.wait_for(
                            _run_risk_pipeline(canonical_wav, session.request_id),
                            timeout=settings.ws_processing_timeout_seconds,
                        )
                    results["risk_assessment"] = {"status": "completed", "data": risk_res}
                    risk_ok = True
                except Exception as exc:
                    logger.error("ws_combined_risk_failed", extra={"session_id": session.session_id, "error": str(exc)})
                    results["risk_assessment"] = {"status": "failed", "error": "Risk assessment failed."}
                    risk_ok = False
            else:
                async with concurrency_manager.acquire_slot():
                    df_res, risk_res = await asyncio.gather(
                        asyncio.wait_for(
                            _run_deepfake_pipeline(canonical_wav, session.request_id),
                            timeout=settings.ws_processing_timeout_seconds,
                        ),
                        asyncio.wait_for(
                            _run_risk_pipeline(canonical_wav, session.request_id),
                            timeout=settings.ws_processing_timeout_seconds,
                        ),
                        return_exceptions=True,
                    )

                df_ok = not isinstance(df_res, BaseException)
                risk_ok = not isinstance(risk_res, BaseException)

                if df_ok:
                    results["deepfake_detection"] = {"status": "completed", "data": df_res}
                else:
                    logger.error("ws_combined_deepfake_failed", extra={"session_id": session.session_id, "error": str(df_res)})
                    results["deepfake_detection"] = {"status": "failed", "error": "Deepfake detection failed."}

                if risk_ok:
                    results["risk_assessment"] = {"status": "completed", "data": risk_res}
                else:
                    logger.error("ws_combined_risk_failed", extra={"session_id": session.session_id, "error": str(risk_res)})
                    results["risk_assessment"] = {"status": "failed", "error": "Risk assessment failed."}

            if df_ok and risk_ok:
                overall_status = "completed"
            elif df_ok or risk_ok:
                overall_status = "partial_success"
            else:
                overall_status = "failed"

        await _send_json_safe(
            websocket,
            {
                "type": "final_result",
                "session_id": session.session_id,
                "mode": session.mode,
                "status": overall_status,
                "results": results,
            },
        )
        _log_ws_event("INFO", "FINAL_RESULT_SEND_COMPLETED", session_id=session.session_id, request_id=session.request_id, mode=session.mode, status=overall_status)

    except WebSocketDisconnect:
        if session is not None:
            logger.info("ws_client_disconnected", extra={"session_id": session.session_id})
    finally:
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
            try:
                await worker_task
            except (asyncio.CancelledError, Exception):
                pass
        if session is not None:
            _log_ws_event("INFO", "WS_SESSION_CLEANUP_COMPLETED", session_id=session.session_id, request_id=session.request_id, total_bytes=session.total_bytes, windows_completed=len(session.segment_predictions), failed_windows=len(session.failed_windows))
            session.close()
            async with _sessions_lock:
                _active_sessions.pop(session.session_id, None)
