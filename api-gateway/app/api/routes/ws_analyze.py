"""Real-time WebSocket audio streaming endpoint (/ws/v1/analyze)."""

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.config import settings
from app.core.security import extract_ws_api_key, validate_api_key
from app.services.deepfake_report import build_deepfake_report
from app.services.audio_window_buffer import AudioBufferError
from app.services.streaming_session import (
    MaxSessionsExceededError,
    StreamingSession,
    build_completion_payload,
    run_window_inference,
    session_manager,
)

logger = logging.getLogger("ws_analyze")
router = APIRouter()


async def _send_json_safe(websocket: WebSocket, payload: Dict[str, Any]) -> bool:
    """Send JSON over WebSocket, returning False if connection is already closed."""
    try:
        await websocket.send_json(payload)
        return True
    except Exception:
        return False


async def _inference_worker(
    websocket: WebSocket,
    session: StreamingSession,
    cloud_client: Any = None,
) -> None:
    """Background worker consuming 5s windows from bounded queue and streaming predictions."""
    try:
        while True:
            window = await session.queue.get()
            if window is None:
                session.queue.task_done()
                break

            try:
                segment = await asyncio.wait_for(
                    run_window_inference(session, window, cloud_client=cloud_client),
                    timeout=settings.ws_processing_timeout_seconds,
                )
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
                    },
                )
                await _send_json_safe(
                    websocket,
                    {
                        "type": "progress",
                        "session_id": session.session_id,
                        "windows_completed": len(session.segment_predictions),
                        "received_duration": session.buffer.total_received_duration_seconds,
                        "queue_depth": session.queue.qsize(),
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_msg = f"Window {window.window_index} inference failed: {exc}"
                session.errors.append(err_msg)
                logger.error(
                    "ws_window_inference_error",
                    extra={"session_id": session.session_id, "window_index": window.window_index, "error": str(exc)},
                )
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
                session.queue.task_done()
    except asyncio.CancelledError:
        logger.info("ws_worker_cancelled", extra={"session_id": session.session_id})
        raise


@router.websocket("/ws/v1/analyze")
async def websocket_analyze(websocket: WebSocket) -> None:
    """WebSocket endpoint for real-time 5-second windowed audio streaming."""
    api_key = extract_ws_api_key(websocket)
    if not validate_api_key(api_key):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    session: Optional[StreamingSession] = None
    worker_task: Optional[asyncio.Task] = None

    try:
        # 1. Wait for initialization message
        try:
            init_raw = await asyncio.wait_for(
                websocket.receive_text(),
                timeout=settings.ws_idle_timeout_seconds,
            )
        except asyncio.TimeoutError:
            await _send_json_safe(
                websocket,
                {"type": "error", "error_code": "IDLE_TIMEOUT", "detail": "Timed out waiting for start message."},
            )
            await websocket.close(code=1008)
            return

        try:
            init_msg = json.loads(init_raw)
        except json.JSONDecodeError:
            await _send_json_safe(
                websocket,
                {"type": "error", "error_code": "MALFORMED_JSON", "detail": "Initialization message must be valid JSON."},
            )
            await websocket.close(code=1003)
            return

        if not isinstance(init_msg, dict) or init_msg.get("type") != "start":
            await _send_json_safe(
                websocket,
                {"type": "error", "error_code": "INVALID_START", "detail": "First message must have type='start'."},
            )
            await websocket.close(code=1003)
            return

        session_id = str(init_msg.get("session_id") or f"ws_{uuid.uuid4().hex[:12]}")
        audio_format = str(init_msg.get("audio_format") or "pcm_s16le")
        try:
            raw_sr = init_msg.get("sample_rate")
            raw_ch = init_msg.get("channels")
            raw_wd = init_msg.get("window_duration")
            sample_rate = int(16000 if raw_sr is None else raw_sr)
            channels = int(1 if raw_ch is None else raw_ch)
            window_duration = float(
                settings.ws_default_window_duration_seconds if raw_wd is None else raw_wd
            )
        except (TypeError, ValueError):
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "session_id": session_id,
                    "error_code": "INVALID_CONFIG",
                    "detail": "sample_rate, channels, and window_duration must be valid numbers.",
                },
            )
            await websocket.close(code=1003)
            return

        if window_duration <= 0 or window_duration > settings.ws_max_audio_duration_seconds:
            await _send_json_safe(
                websocket,
                {
                    "type": "error",
                    "session_id": session_id,
                    "error_code": "INVALID_CONFIG",
                    "detail": f"window_duration must be > 0 and <= {settings.ws_max_audio_duration_seconds}s.",
                },
            )
            await websocket.close(code=1003)
            return

        try:
            session = await session_manager.create_session(
                session_id=session_id,
                sample_rate=sample_rate,
                channels=channels,
                audio_format=audio_format,
                window_duration=window_duration,
            )
        except MaxSessionsExceededError as exc:
            await _send_json_safe(
                websocket,
                {"type": "error", "session_id": session_id, "error_code": "MAX_SESSIONS_EXCEEDED", "detail": str(exc)},
            )
            await websocket.close(code=1013)
            return
        except AudioBufferError as exc:
            await _send_json_safe(
                websocket,
                {"type": "error", "session_id": session_id, "error_code": exc.code, "detail": exc.message},
            )
            await websocket.close(code=1003)
            return
        except ValueError as exc:
            await _send_json_safe(
                websocket,
                {"type": "error", "session_id": session_id, "error_code": "DUPLICATE_SESSION", "detail": str(exc)},
            )
            await websocket.close(code=1008)
            return

        session.processing_state = "streaming"
        worker_task = asyncio.create_task(_inference_worker(websocket, session))

        await _send_json_safe(
            websocket,
            {
                "type": "ready",
                "session_id": session.session_id,
                "audio_format": audio_format,
                "sample_rate": sample_rate,
                "channels": channels,
                "window_duration": window_duration,
                "window_bytes": session.buffer.window_bytes,
            },
        )

        # 2. Stream binary audio frames and control messages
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
                break

            if message.get("type") == "websocket.disconnect":
                break

            session.touch()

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
                    break
                try:
                    windows = session.buffer.append(chunk)
                except AudioBufferError as exc:
                    await _send_json_safe(
                        websocket,
                        {"type": "error", "session_id": session.session_id, "error_code": exc.code, "detail": exc.message},
                    )
                    await websocket.close(code=1009 if exc.code == "BUFFER_LIMIT_EXCEEDED" else 1003)
                    break

                for w in windows:
                    await session.queue.put(w)
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "window_received",
                            "session_id": session.session_id,
                            "window_index": w.window_index,
                            "start": w.start_seconds,
                            "end": w.end_seconds,
                            "queue_depth": session.queue.qsize(),
                        },
                    )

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
                        continue  # Ignore duplicate end messages safely
                    session.end_received = True
                    session.processing_state = "finalizing"

                    tail = session.buffer.flush()
                    if tail is not None:
                        await session.queue.put(tail)
                        await _send_json_safe(
                            websocket,
                            {
                                "type": "window_received",
                                "session_id": session.session_id,
                                "window_index": tail.window_index,
                                "start": tail.start_seconds,
                                "end": tail.end_seconds,
                                "is_partial": True,
                                "queue_depth": session.queue.qsize(),
                            },
                        )

                    await session.queue.put(None)
                    if worker_task is not None:
                        await worker_task

                    session.completed = True
                    session.processing_state = "completed"
                    completion = build_completion_payload(session)
                    segs_for_report = [
                        {
                            "window_index": s.get("window_index", 0),
                            "start": s.get("start", 0.0),
                            "end": s.get("end", 0.0),
                            "valid_duration": s.get("valid_duration", 0.0),
                            "is_partial": s.get("is_partial", False),
                            "result": str(s.get("result", "INCONCLUSIVE")).upper(),
                            "confidence": float(s.get("confidence", 0.0)),
                            "is_deepfake": str(s.get("result", "")).upper() in {"FAKE", "SPOOF", "SPOOFED"},
                        }
                        for s in completion.get("segments", [])
                        if str(s.get("status", "completed")) != "failed"
                    ]
                    failed_for_report = [
                        s for s in completion.get("segments", [])
                        if str(s.get("status", "")) == "failed"
                    ]
                    canonical_report = build_deepfake_report(
                        segment_results=segs_for_report,
                        audio_metadata={
                            "total_duration_seconds": completion.get("actual_audio_duration", 0.0),
                            "window_duration_seconds": float(getattr(session.buffer, "window_duration", settings.ws_default_window_duration_seconds)),
                            "sample_rate": session.buffer.sample_rate,
                            "channels": session.buffer.channels,
                            "audio_format": "pcm_s16le",
                        },
                        failed_segments=failed_for_report,
                    )
                    completion["final_verdict"] = canonical_report["final_verdict"]
                    completion["audio_analysis"] = canonical_report["audio_analysis"]
                    completion["segment_predictions"] = canonical_report["segment_predictions"]
                    completion["summary"] = canonical_report["summary"]
                    await _send_json_safe(websocket, completion)
                    logger.info(
                        "ws_session_completed",
                        extra={
                            "session_id": session.session_id,
                            "windows_processed": completion["windows_processed"],
                            "actual_audio_duration": completion["actual_audio_duration"],
                            "global_result": completion["global_result"],
                        },
                    )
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
            await session_manager.remove_session(session.session_id)
