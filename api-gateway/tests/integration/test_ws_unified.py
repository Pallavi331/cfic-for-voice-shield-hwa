"""Comprehensive tests for unified WebSocket endpoint (/ws/analyze)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes import ws_unified
from app.core.config import settings
from app.main import app
from app.schemas.v1_endpoints import DeepfakeDetectionResult, RiskAssessmentResult

client = TestClient(app)
VALID_HEADERS = {"X-API-Key": settings.api_key}


def _pcm_chunk(duration_ms: int = 200, sample_rate: int = 16000) -> bytes:
    """Generate silent 16-bit mono PCM bytes."""
    num_samples = int(sample_rate * duration_ms / 1000)
    return b"\x00\x00" * num_samples


def _mock_deepfake_result() -> DeepfakeDetectionResult:
    return DeepfakeDetectionResult(label="GENUINE", confidence=0.92, is_deepfake=False)


def _mock_risk_result() -> RiskAssessmentResult:
    return RiskAssessmentResult(
        transcript="Hello, this is a test call.",
        risk_score=15,
        risk_level="LOW",
        indicators=[],
        summary="Low conversational risk.",
    )


class TestUnifiedWSAuthAndModeSelection:
    def test_missing_api_key_rejected(self):
        with client.websocket_connect("/ws/analyze") as ws:
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "UNAUTHORIZED"

    def test_query_param_api_key_accepted(self):
        with client.websocket_connect(f"/ws/analyze?api_key={settings.api_key}") as ws:
            ws.send_json({"type": "start", "mode": "deepfake_detection"})
            started = ws.receive_json()
            assert started["type"] == "session_started"
            assert started["mode"] == "deepfake_detection"
            assert started["status"] == "ready"

    def test_invalid_mode_rejected(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({"type": "start", "mode": "unknown_mode"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "INVALID_MODE"

    def test_missing_mode_rejected(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({"type": "start"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "INVALID_MODE"

    def test_malformed_start_json_rejected(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_text("{not valid json")
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "MALFORMED_JSON"

    def test_invalid_sample_rate_rejected(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({
                "type": "start",
                "mode": "deepfake_detection",
                "config": {"sample_rate": 1000},
            })
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "INVALID_SAMPLE_RATE"


class TestUnifiedWSPipelineIsolation:
    def test_deepfake_mode_invokes_only_pellav2(self):
        df_mock = AsyncMock(return_value=_mock_deepfake_result())
        risk_mock = AsyncMock(return_value=_mock_risk_result())

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "df-only-1"})
            started = ws.receive_json()
            assert started["type"] == "session_started"

            ws.send_bytes(_pcm_chunk(200))
            ws.send_json({"type": "end", "session_id": "df-only-1"})

            proc = ws.receive_json()
            assert proc["type"] == "processing"
            assert proc["stage"] == "deepfake_detection"

            final = ws.receive_json()
            assert final["type"] == "final_result"
            assert final["mode"] == "deepfake_detection"
            assert final["status"] == "completed"
            assert final["results"]["deepfake_detection"]["status"] == "completed"
            assert final["results"]["deepfake_detection"]["data"]["label"] == "GENUINE"
            assert "risk_assessment" not in final["results"]

        df_mock.assert_awaited_once()
        risk_mock.assert_not_awaited()

    def test_risk_mode_invokes_only_risk_service(self):
        df_mock = AsyncMock(return_value=_mock_deepfake_result())
        risk_mock = AsyncMock(return_value=_mock_risk_result())

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "risk_assessment", "session_id": "risk-only-1"})
            assert ws.receive_json()["type"] == "session_started"

            ws.send_bytes(_pcm_chunk(200))
            ws.send_json({"type": "end", "session_id": "risk-only-1"})

            proc = ws.receive_json()
            assert proc["type"] == "processing"
            assert proc["stage"] == "risk_assessment"

            final = ws.receive_json()
            assert final["type"] == "final_result"
            assert final["mode"] == "risk_assessment"
            assert final["status"] == "completed"
            assert final["results"]["risk_assessment"]["status"] == "completed"
            assert final["results"]["risk_assessment"]["data"]["risk_level"] == "LOW"
            assert "deepfake_detection" not in final["results"]

        risk_mock.assert_awaited_once()
        df_mock.assert_not_awaited()

    def test_combined_mode_invokes_both_and_succeeds(self):
        df_mock = AsyncMock(return_value=_mock_deepfake_result())
        risk_mock = AsyncMock(return_value=_mock_risk_result())

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "combined", "session_id": "comb-1"})
            assert ws.receive_json()["type"] == "session_started"

            # Multiple variable-sized chunks
            ws.send_bytes(_pcm_chunk(100))
            ws.send_bytes(_pcm_chunk(300))
            ws.send_bytes(_pcm_chunk(150))
            ws.send_json({"type": "end", "session_id": "comb-1"})
            # Duplicate end should be ignored safely
            ws.send_json({"type": "end", "session_id": "comb-1"})

            p1 = ws.receive_json()
            p2 = ws.receive_json()
            assert {p1["stage"], p2["stage"]} == {"deepfake_detection", "risk_assessment"}

            final = ws.receive_json()
            assert final["type"] == "final_result"
            assert final["mode"] == "combined"
            assert final["status"] == "completed"
            assert final["results"]["deepfake_detection"]["status"] == "completed"
            assert final["results"]["risk_assessment"]["status"] == "completed"

        df_mock.assert_awaited_once()
        risk_mock.assert_awaited_once()

    def test_combined_mode_partial_success_when_one_fails(self):
        df_mock = AsyncMock(return_value=_mock_deepfake_result())
        risk_mock = AsyncMock(side_effect=RuntimeError("RIAS unavailable"))

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "combined", "session_id": "comb-partial"})
            assert ws.receive_json()["type"] == "session_started"

            ws.send_bytes(_pcm_chunk(200))
            ws.send_json({"type": "end", "session_id": "comb-partial"})

            ws.receive_json()
            ws.receive_json()
            final = ws.receive_json()
            assert final["type"] == "final_result"
            assert final["status"] == "partial_success"
            assert final["results"]["deepfake_detection"]["status"] == "completed"
            assert final["results"]["risk_assessment"]["status"] == "failed"
            assert "error" in final["results"]["risk_assessment"]


class TestUnifiedWSStreamingAndSessionManagement:
    def test_empty_chunk_rejected(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({"type": "start", "mode": "deepfake_detection"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(b"")
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "EMPTY_CHUNK"

    def test_max_payload_exceeded(self):
        with (
            patch.object(settings, "ws_max_buffer_bytes", 100),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(b"\x00" * 150)
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "PAYLOAD_TOO_LARGE"

    def test_session_cleanup_after_disconnect(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "cleanup-1"})
            assert ws.receive_json()["type"] == "session_started"
            assert "cleanup-1" in ws_unified._active_sessions

        assert "cleanup-1" not in ws_unified._active_sessions

    def test_combined_mode_deepfake_failure_partial_success(self):
        df_mock = AsyncMock(side_effect=RuntimeError("PellaV2 unavailable"))
        risk_mock = AsyncMock(return_value=_mock_risk_result())

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "combined", "session_id": "comb-df-fail"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(200))
            ws.send_json({"type": "end", "session_id": "comb-df-fail"})
            ws.receive_json()
            ws.receive_json()
            final = ws.receive_json()
            assert final["status"] == "partial_success"
            assert final["results"]["deepfake_detection"]["status"] == "failed"
            assert final["results"]["risk_assessment"]["status"] == "completed"

    def test_combined_mode_both_fail(self):
        df_mock = AsyncMock(side_effect=RuntimeError("PellaV2 down"))
        risk_mock = AsyncMock(side_effect=RuntimeError("RIAS down"))

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "combined", "session_id": "comb-both-fail"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(200))
            ws.send_json({"type": "end", "session_id": "comb-both-fail"})
            ws.receive_json()
            ws.receive_json()
            final = ws.receive_json()
            assert final["status"] == "failed"
            assert final["results"]["deepfake_detection"]["status"] == "failed"
            assert final["results"]["risk_assessment"]["status"] == "failed"

    def test_multiple_simultaneous_sessions_isolated(self):
        with (
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws1,
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws2,
        ):
            ws1.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "sim-1"})
            ws2.send_json({"type": "start", "mode": "risk_assessment", "session_id": "sim-2"})
            assert ws1.receive_json()["session_id"] == "sim-1"
            assert ws2.receive_json()["session_id"] == "sim-2"
            assert "sim-1" in ws_unified._active_sessions
            assert "sim-2" in ws_unified._active_sessions

        assert "sim-1" not in ws_unified._active_sessions
        assert "sim-2" not in ws_unified._active_sessions
