"""Integration tests for /ws/v1/analyze WebSocket streaming endpoint."""

import struct
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


def _make_pcm(duration_s: float, sample_rate: int = 16000, channels: int = 1) -> bytes:
    total_frames = int(round(duration_s * sample_rate))
    return struct.pack(f"<{total_frames * channels}h", *([100] * (total_frames * channels)))


def _mock_inference_response(chunk_index: int = 0, label: str = "genuine", confidence: float = 0.98):
    is_spoof = label.lower() in ("fake", "spoof", "spoofed")
    return {
        "status": "success",
        "final_outcome": label,
        "spoof": {"label": "spoof" if is_spoof else "genuine", "is_spoof": is_spoof, "confidence": confidence, "status": "success"},
        "lid": {"language": "en", "confidence": 0.99, "status": "success"},
        "asr": {"transcript": "hello world", "status": "success"},
        "rias": {"risk_level": "low", "status": "success"},
        "chunk_index": chunk_index,
    }


def test_ws_7s_stream_one_complete_one_partial():
    client = TestClient(app)
    pcm = _make_pcm(7.0)

    with patch("app.services.streaming_session.cfic_client.run_inference", new_callable=AsyncMock) as mock_inf:
        mock_inf.side_effect = [
            _mock_inference_response(0, "GENUINE", 0.95),
            _mock_inference_response(1, "FAKE", 0.99),
        ]

        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
            ws.send_json({
                "type": "start",
                "session_id": "test_7s",
                "audio_format": "pcm_s16le",
                "sample_rate": 16000,
                "channels": 1,
                "window_duration": 5,
            })
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["window_bytes"] == 160000

            # Send in arbitrary chunks
            ws.send_bytes(pcm[:50000])
            ws.send_bytes(pcm[50000:])
            ws.send_json({"type": "end"})
            # Duplicate end should be ignored safely
            ws.send_json({"type": "end"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "completed":
                    break

            preds = [e for e in events if e["type"] == "prediction"]
            assert len(preds) == 2
            assert preds[0]["start"] == 0.0 and preds[0]["end"] == 5.0 and preds[0]["is_partial"] is False
            assert preds[1]["start"] == 5.0 and preds[1]["end"] == 7.0 and preds[1]["is_partial"] is True

            completed = events[-1]
            assert completed["windows_processed"] == 2
            assert completed["actual_audio_duration"] == 7.0
            assert completed["global_result"] in ("FAKE", "GENUINE", "INCONCLUSIVE")


def test_ws_empty_stream():
    client = TestClient(app)
    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
        ws.send_json({"type": "start", "session_id": "test_empty"})
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        ws.send_json({"type": "end"})
        completed = ws.receive_json()
        assert completed["type"] == "completed"
        assert completed["windows_processed"] == 0
        assert completed["global_result"] == "inconclusive"


def test_ws_invalid_start_and_format():
    client = TestClient(app)
    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
        ws.send_text("not-json")
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["error_code"] == "MALFORMED_JSON"

    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
        ws.send_json({"type": "start", "session_id": "bad_fmt", "audio_format": "mp3"})
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["error_code"] == "UNSUPPORTED_AUDIO_FORMAT"


def test_ws_duplicate_session_id():
    client = TestClient(app)
    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws1:
        ws1.send_json({"type": "start", "session_id": "dup_sess"})
        assert ws1.receive_json()["type"] == "ready"

        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws2:
            ws2.send_json({"type": "start", "session_id": "dup_sess"})
            err = ws2.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "DUPLICATE_SESSION"

        ws1.send_json({"type": "end"})
        assert ws1.receive_json()["type"] == "completed"
