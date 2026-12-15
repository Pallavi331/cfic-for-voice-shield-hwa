"""Contract tests for canonical segment-wise deepfake report across all endpoints."""

import io
import struct
import wave
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.deepfake_report import build_deepfake_report


def _make_wav(duration_s: float = 1.0, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * int(sample_rate * duration_s))
    return buf.getvalue()


def _make_pcm(duration_s: float, sample_rate: int = 16000) -> bytes:
    frames = int(round(duration_s * sample_rate))
    return struct.pack(f"<{frames}h", *([100] * frames))


class TestCanonicalDeepfakeReportBuilder:
    def test_single_fake_and_single_genuine(self):
        fake = build_deepfake_report(
            [{"window_index": 0, "start": 0.0, "end": 5.0, "valid_duration": 5.0, "result": "FAKE", "confidence": 0.99, "is_deepfake": True}],
            {"sample_rate": 16000, "channels": 1, "audio_format": "pcm_s16le"},
        )
        assert fake["final_verdict"] == {"label": "FAKE", "confidence": 0.99, "is_deepfake": True, "risk_level": "HIGH"}
        assert fake["summary"] == {"total_segments": 1, "processed_segments": 1, "fake_segments": 1, "genuine_segments": 0, "failed_segments": 0}
        assert "segment_predictions" not in fake

        genuine = build_deepfake_report(
            [{"window_index": 0, "start": 0.0, "end": 5.0, "valid_duration": 5.0, "result": "GENUINE", "confidence": 0.91, "is_deepfake": False}],
            {"sample_rate": 16000, "channels": 1, "audio_format": "pcm_s16le"},
        )
        assert genuine["final_verdict"] == {"label": "GENUINE", "confidence": 0.91, "is_deepfake": False, "risk_level": "LOW"}
        assert genuine["summary"] == {"total_segments": 1, "processed_segments": 1, "fake_segments": 0, "genuine_segments": 1, "failed_segments": 0}

    def test_mixed_partial_and_failed_segments(self):
        report = build_deepfake_report(
            [
                {"window_index": 0, "start": 0.0, "end": 5.0, "valid_duration": 5.0, "result": "FAKE", "confidence": 0.9938, "is_deepfake": True},
                {"window_index": 2, "start": 10.0, "end": 12.0, "valid_duration": 2.0, "result": "GENUINE", "confidence": 0.8721, "is_deepfake": False},
            ],
            {"sample_rate": 16000, "channels": 1, "audio_format": "pcm_s16le"},
            failed_segments=[{"window_index": 1, "start": 5.0, "end": 10.0}],
        )
        assert report["final_verdict"]["label"] == "FAKE"
        assert report["audio_analysis"]["total_segments"] == 3
        assert report["audio_analysis"]["failed_segments"] == 1
        assert [s["segment_id"] for s in report["segments"]] == [1, 2, 3]
        assert report["segments"][1]["status"] == "FAILED"
        assert "segment_predictions" not in report

    def test_all_failed_or_empty_returns_inconclusive(self):
        report = build_deepfake_report([], {"sample_rate": 16000}, failed_segments=[{"window_index": 0, "start": 0.0, "end": 5.0}])
        assert report["final_verdict"]["label"] == "INCONCLUSIVE"
        assert report["summary"]["failed_segments"] == 1


class TestEndpointCanonicalContract:
    def test_http_detect_returns_canonical_report(self):
        client = TestClient(app)
        mock_pella = AsyncMock(return_value={"status": "success", "prediction": "FAKE", "score": 0.982})
        with patch("app.services.deepfake_service.deepfake_service.pella_client.predict", mock_pella):
            resp = client.post(
                "/api/v1/detect",
                headers={"X-API-Key": settings.api_key},
                files={"file": ("sample.wav", _make_wav(1.0), "audio/wav")},
            )
        assert resp.status_code == 200
        res = resp.json()["result"]
        for key in ("final_verdict", "audio_analysis", "segments", "summary"):
            assert key in res
        assert "segment_predictions" not in res
        assert res["final_verdict"]["label"] == "FAKE"
        assert len(res["segments"]) == 1

    def test_ws_v1_analyze_returns_canonical_report(self):
        client = TestClient(app)
        pcm = _make_pcm(6.0)
        mock_inf = AsyncMock(
            return_value={
                "status": "success",
                "final_outcome": "FAKE",
                "spoof": {"label": "spoof", "is_spoof": True, "confidence": 0.95, "status": "success"},
                "lid": {"language": "en", "confidence": 0.99, "status": "success"},
                "asr": {"transcript": "test", "status": "success"},
                "rias": {"risk_level": "low", "status": "success"},
            }
        )
        with patch("app.services.streaming_session.cfic_client.run_inference", mock_inf):
            with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
                ws.send_json({"type": "start", "session_id": "contract_v1", "audio_format": "pcm_s16le", "sample_rate": 16000, "channels": 1})
                assert ws.receive_json()["type"] == "ready"
                ws.send_bytes(pcm)
                ws.send_json({"type": "end"})
                while True:
                    msg = ws.receive_json()
                    if msg["type"] == "completed":
                        for key in ("final_verdict", "audio_analysis", "segments", "summary"):
                            assert key in msg
                        assert "segment_predictions" not in msg
                        assert len(msg["segments"]) == 2
                        break
