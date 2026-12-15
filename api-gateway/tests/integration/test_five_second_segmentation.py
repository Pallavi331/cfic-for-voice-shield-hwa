"""Tests for shared 5-second audio segmentation and HTTP/WS segment inference."""

import io
import struct
import wave
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.audio_segmenter import segment_canonical_audio
from app.services.audio_window_buffer import AudioBufferError


def _make_pcm(duration_s: float, sample_rate: int = 16000) -> bytes:
    frames = int(round(duration_s * sample_rate))
    return struct.pack(f"<{frames}h", *([100] * frames))


def _make_wav(duration_s: float, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(_make_pcm(duration_s, sample_rate))
    return buf.getvalue()


class TestAudioSegmenter:
    @pytest.mark.parametrize(
        "duration_s,expected_count,last_duration",
        [
            (1.0, 1, 1.0),
            (5.0, 1, 5.0),
            (10.0, 2, 5.0),
            (12.0, 3, 2.0),
            (30.0, 6, 5.0),
            (62.0, 13, 2.0),
        ],
    )
    def test_durations_produce_expected_5s_segments(self, duration_s, expected_count, last_duration):
        windows = segment_canonical_audio(_make_pcm(duration_s), sample_rate=16000, channels=1)
        assert len(windows) == expected_count
        assert windows[0].start_seconds == 0.0
        assert windows[-1].valid_duration_seconds == pytest.approx(last_duration, abs=1e-3)

    def test_empty_audio_rejected(self):
        with pytest.raises(AudioBufferError):
            segment_canonical_audio(b"")


class TestHTTPFiveSecondSegmentation:
    def test_http_detect_12s_produces_3_segments(self):
        client = TestClient(app)
        mock_pella = AsyncMock(
            side_effect=[
                {"status": "success", "prediction": "FAKE", "score": 0.99},
                {"status": "success", "prediction": "GENUINE", "score": 0.85},
                {"status": "success", "prediction": "FAKE", "score": 0.95},
            ]
        )
        with patch("app.services.deepfake_service.deepfake_service.pella_client.predict", mock_pella):
            resp = client.post(
                "/api/v1/detect",
                headers={"X-API-Key": settings.api_key},
                files={"file": ("test_12s.wav", _make_wav(12.0), "audio/wav")},
            )
        assert resp.status_code == 200
        res = resp.json()["result"]
        assert len(res["segments"]) == 3
        assert "segment_predictions" not in res
        assert res["audio_analysis"]["total_segments"] == 3
        assert res["summary"] == {"total_segments": 3, "processed_segments": 3, "fake_segments": 2, "genuine_segments": 1, "failed_segments": 0}
        assert res["final_verdict"]["label"] == "FAKE"

    def test_http_detect_30s_produces_6_segments(self):
        client = TestClient(app)
        mock_pella = AsyncMock(return_value={"status": "success", "prediction": "GENUINE", "score": 0.92})
        with patch("app.services.deepfake_service.deepfake_service.pella_client.predict", mock_pella):
            resp = client.post(
                "/api/v1/detect",
                headers={"X-API-Key": settings.api_key},
                files={"file": ("test_30s.wav", _make_wav(30.0), "audio/wav")},
            )
        assert resp.status_code == 200
        res = resp.json()["result"]
        assert len(res["segments"]) == 6
        assert "segment_predictions" not in res
        assert mock_pella.await_count == 6
        assert res["final_verdict"]["label"] == "GENUINE"
