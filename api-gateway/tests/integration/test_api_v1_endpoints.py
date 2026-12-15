"""Integration tests for the three-endpoint /api/v1 architecture."""

import io
import struct
import wave
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from app.core.config import settings
from app.main import app
from app.schemas.analysis import AnalysisResponse, FinalOutcome, RiskLevel

client = TestClient(app)
HEADERS = {"X-API-Key": settings.api_key}


def _make_wav_bytes(duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    num_frames = int(duration_s * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<" + "h" * num_frames, *([0] * num_frames)))
    return buf.getvalue()


def test_detect_valid_audio_calls_pellav2_only():
    wav_bytes = _make_wav_bytes()
    mock_pella = AsyncMock(
        return_value={"status": "success", "prediction": "FAKE", "score": 0.982}
    )
    mock_cloud = AsyncMock()

    with (
        patch("app.services.deepfake_service.deepfake_service.pella_client.predict", mock_pella),
        patch("app.services.risk_assessment_service.risk_assessment_service.cloud_client.run_inference", mock_cloud),
    ):
        resp = client.post(
            "/api/v1/detect",
            headers=HEADERS,
            files={"file": ("sample.wav", wav_bytes, "audio/wav")},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["task"] == "deepfake_detection"
    assert body["result"]["label"] == "FAKE"
    assert body["result"]["confidence"] == 0.982
    assert body["result"]["is_deepfake"] is True
    assert body["result"]["final_verdict"]["label"] == "FAKE"
    assert len(body["result"]["segments"]) == 1
    assert "segment_predictions" not in body["result"]
    mock_pella.assert_awaited_once()
    mock_cloud.assert_not_called()


def test_detect_invalid_audio_returns_400_or_415():
    resp = client.post(
        "/api/v1/detect",
        headers=HEADERS,
        files={"file": ("bad.txt", b"not audio", "text/plain")},
    )
    assert resp.status_code in (400, 415)


def test_detect_missing_audio_returns_422():
    resp = client.post("/api/v1/detect", headers=HEADERS)
    assert resp.status_code == 422


def test_risk_assessment_audio_en_te_hi_skips_pellav2():
    wav_bytes = _make_wav_bytes()
    cases = [
        ("en", "Share your OTP immediately", "HIGH", 87),
        ("te", "మీ బ్యాంక్ ఖాతా వివరాలు పంపండి", "HIGH", 87),
        ("hi", "कृपया अपना ओटीपी साझा करें", "MEDIUM", 55),
    ]
    for lang, transcript, risk_level, risk_score in cases:
        mock_cloud = AsyncMock(
            return_value={
                "status": "success",
                "lid": {"status": "success", "language": lang},
                "spoof": {"status": "skipped", "prediction": None, "score": None},
                "transcription": {"status": "success", "text": transcript, "language": lang},
                "rias": {"status": "success", "risk_level": risk_level},
            }
        )
        mock_pella = AsyncMock()

        with (
            patch("app.services.risk_assessment_service.risk_assessment_service.cloud_client.run_inference", mock_cloud),
            patch("app.services.deepfake_service.deepfake_service.pella_client.predict", mock_pella),
        ):
            resp = client.post(
                "/api/v1/risk-assessment",
                headers=HEADERS,
                files={"file": ("sample.wav", wav_bytes, "audio/wav")},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["task"] == "risk_assessment"
        assert body["result"]["risk_score"] == risk_score
        assert body["result"]["risk_level"] == risk_level
        assert body["result"]["language"] == lang
        assert body["result"]["transcript"] == transcript
        assert mock_cloud.call_args.kwargs.get("skip_spoof") is True
        mock_pella.assert_not_called()


def test_risk_assessment_unsupported_language_and_failures():
    wav_bytes = _make_wav_bytes()

    # Unsupported language -> 422
    mock_unsup = AsyncMock(
        return_value={
            "status": "inconclusive",
            "lid": {"status": "success", "language": "kn"},
            "transcription": {"status": "unsupported_language", "text": None},
            "rias": {"status": "skipped", "risk_level": "INCONCLUSIVE"},
        }
    )
    with patch("app.services.risk_assessment_service.risk_assessment_service.cloud_client.run_inference", mock_unsup):
        r1 = client.post("/api/v1/risk-assessment", headers=HEADERS, files={"file": ("s.wav", wav_bytes, "audio/wav")})
    assert r1.status_code == 422
    assert r1.json()["error_code"] == "UNSUPPORTED_OR_UNCERTAIN_LANGUAGE"

    # ASR failure -> 503
    mock_asr_fail = AsyncMock(
        return_value={
            "status": "inconclusive",
            "lid": {"status": "success", "language": "te"},
            "transcription": {"status": "error", "text": None},
            "rias": {"status": "skipped", "risk_level": "INCONCLUSIVE"},
        }
    )
    with patch("app.services.risk_assessment_service.risk_assessment_service.cloud_client.run_inference", mock_asr_fail):
        r2 = client.post("/api/v1/risk-assessment", headers=HEADERS, files={"file": ("s.wav", wav_bytes, "audio/wav")})
    assert r2.status_code == 503
    assert r2.json()["error_code"] == "TRANSCRIPTION_FAILED"

    # RIAS failure -> 503
    mock_rias_fail = AsyncMock(
        return_value={
            "status": "inconclusive",
            "lid": {"status": "success", "language": "en"},
            "transcription": {"status": "success", "text": "Hello world"},
            "rias": {"status": "error", "risk_level": "INCONCLUSIVE", "failure_reason": "RIAS down"},
        }
    )
    with patch("app.services.risk_assessment_service.risk_assessment_service.cloud_client.run_inference", mock_rias_fail):
        r3 = client.post("/api/v1/risk-assessment", headers=HEADERS, files={"file": ("s.wav", wav_bytes, "audio/wav")})
    assert r3.status_code == 503
    assert r3.json()["error_code"] == "RISK_ENGINE_UNAVAILABLE"

    # Missing audio -> 422
    r4 = client.post("/api/v1/risk-assessment", headers=HEADERS)
    assert r4.status_code == 422


def test_combined_analyze_success():
    wav_bytes = _make_wav_bytes()
    mock_orchestrator = AsyncMock(
        return_value=AnalysisResponse(
            request_id="req-1",
            final_outcome=FinalOutcome.FAKE,
            reason_code="ACOUSTIC_SPOOF_DETECTED",
            pella_status="success",
            rias_transcription_status="success",
            rias_risk_status="success",
            rias_risk_level=RiskLevel.HIGH,
        )
    )

    with patch("app.api.v1.routes.analysis.analyze_audio", mock_orchestrator):
        resp = client.post(
            "/api/v1/analyze",
            headers=HEADERS,
            files={"file": ("sample.wav", wav_bytes, "audio/wav")},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["task"] == "combined_analysis"
    assert body["result"]["deepfake_detection"]["label"] == "FAKE"
    assert body["result"]["deepfake_detection"]["is_deepfake"] is True
    assert body["result"]["risk_assessment"] == {"risk_score": 87, "risk_level": "HIGH"}
    assert body["result"]["overall_status"] == "HIGH_RISK"
    mock_orchestrator.assert_awaited_once()


def test_combined_analyze_pella_failure_returns_503():
    wav_bytes = _make_wav_bytes()
    mock_orchestrator = AsyncMock(
        return_value=AnalysisResponse(
            request_id="req-2",
            final_outcome=FinalOutcome.INCONCLUSIVE,
            reason_code="ACOUSTIC_EVIDENCE_UNAVAILABLE",
            pella_status="error",
            rias_transcription_status="success",
            rias_risk_status="success",
            rias_risk_level=RiskLevel.LOW,
        )
    )

    with patch("app.api.v1.routes.analysis.analyze_audio", mock_orchestrator):
        resp = client.post(
            "/api/v1/analyze",
            headers=HEADERS,
            files={"file": ("sample.wav", wav_bytes, "audio/wav")},
        )

    assert resp.status_code == 503
    assert resp.json()["error_code"] == "MODEL_SERVICE_UNAVAILABLE"


def test_combined_analyze_risk_engine_failure_returns_503():
    wav_bytes = _make_wav_bytes()
    mock_orchestrator = AsyncMock(
        return_value=AnalysisResponse(
            request_id="req-3",
            final_outcome=FinalOutcome.INCONCLUSIVE,
            reason_code="RIAS_EVIDENCE_UNAVAILABLE",
            pella_status="success",
            rias_transcription_status="success",
            rias_risk_status="error",
            rias_risk_level=None,
        )
    )

    with patch("app.api.v1.routes.analysis.analyze_audio", mock_orchestrator):
        resp = client.post(
            "/api/v1/analyze",
            headers=HEADERS,
            files={"file": ("sample.wav", wav_bytes, "audio/wav")},
        )

    assert resp.status_code == 503
    assert resp.json()["error_code"] == "RISK_ENGINE_UNAVAILABLE"


def test_openapi_docs_include_all_three_v1_endpoints():
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json()["paths"]
    assert "/api/v1/detect" in paths
    assert "/api/v1/risk-assessment" in paths
    assert "/api/v1/analyze" in paths
    assert "/v1/analyze" in paths
