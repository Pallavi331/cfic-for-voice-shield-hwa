"""Unified WebSocket Secure (WSS) endpoint (/ws/analyze) with three operating modes."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import tempfile
import uuid
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional, Set

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.concurrency import concurrency_manager
from app.core.config import settings
from app.core.security import validate_api_key
from app.services.audio_decoder import AudioDecodeError, audio_decoder
from app.services.deepfake_service import deepfake_service
from app.services.risk_assessment_service import risk_assessment_service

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
    spool: tempfile.SpooledTemporaryFile = field(
        default_factory=lambda: tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    )

    def append_chunk(self, chunk: bytes) -> None:
        self.spool.write(chunk)
        self.chunk_count += 1
        self.total_bytes += len(chunk)

    def read_all(self) -> bytes:
        self.spool.seek(0)
        return self.spool.read()

    def close(self) -> None:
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


def _extract_ws_api_key(websocket: WebSocket) -> Optional[str]:
    """Extract API key from X-API-Key header or api_key query parameter."""
    header_key = websocket.headers.get("x-api-key") or websocket.headers.get("X-API-Key")
    if header_key:
        return header_key
    return websocket.query_params.get("api_key")


@router.websocket("/ws/analyze")
async def unified_websocket_analyze(websocket: WebSocket) -> None:
    """Unified WebSocket endpoint supporting deepfake_detection, risk_assessment, and combined modes."""
    await websocket.accept()

    api_key = _extract_ws_api_key(websocket)
    if not validate_api_key(api_key):
        await _send_json_safe(
            websocket,
            {
                "type": "error",
                "error_code": "UNAUTHORIZED",
                "detail": "Missing or invalid API key.",
            },
        )
        await websocket.close(code=1008)
        return

    async with _sessions_lock:
        if len(_active_sessions) >= settings.ws_max_concurrent_sessions:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "MAX_SESSIONS_EXCEEDED",
                    "detail": "Maximum concurrent WebSocket sessions reached.",
                },
            )
            await websocket.close(code=1013)
            return

    session: Optional[UnifiedWSSession] = None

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

        if not (8000 <= sample_rate <= 48000):
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "error_code": "INVALID_SAMPLE_RATE",
                    "detail": "sample_rate must be between 8000 and 48000 Hz.",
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

            session = UnifiedWSSession(
                session_id=session_id,
                request_id=request_id,
                mode=mode,  # type: ignore[arg-type]
                sample_rate=sample_rate,
                channels=channels,
                audio_format=audio_format,
                language=language,
                chunk_duration_ms=chunk_duration_ms,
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

    except WebSocketDisconnect:
        if session is not None:
            logger.info("ws_client_disconnected", extra={"session_id": session.session_id})
    finally:
        if session is not None:
            session.close()
            async with _sessions_lock:
                _active_sessions.pop(session.session_id, None)
