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


class TestUnifiedWSIncrementalStreaming:
    def test_incremental_predictions_arrive_before_end_event(self):
        df_mock = AsyncMock(side_effect=[
            DeepfakeDetectionResult(label="GENUINE", confidence=0.91, is_deepfake=False),
            DeepfakeDetectionResult(label="FAKE", confidence=0.97, is_deepfake=True),
        ])

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "inc-pre-end"})
            assert ws.receive_json()["type"] == "session_started"

            # Send 5s PCM to trigger first complete window BEFORE sending end
            ws.send_bytes(_pcm_chunk(5000))
            w_recv = ws.receive_json()
            pred = ws.receive_json()
            prog = ws.receive_json()

            assert w_recv["type"] == "window_received"
            assert w_recv["window_index"] == 0
            assert pred["type"] == "prediction"
            assert pred["window_index"] == 0
            assert pred["start"] == 0.0 and pred["end"] == 5.0
            assert pred["is_partial"] is False
            assert pred["result"] == "GENUINE"
            assert prog["type"] == "progress"
            assert prog["windows_completed"] == 1

            # Send 2s partial tail, then end
            ws.send_bytes(_pcm_chunk(2000))
            ws.send_json({"type": "end", "session_id": "inc-pre-end"})

            tail_events = []
            while True:
                msg = ws.receive_json()
                tail_events.append(msg)
                if msg["type"] == "final_result":
                    break

            tail_preds = [e for e in tail_events if e["type"] == "prediction"]
            assert len(tail_preds) == 1
            assert tail_preds[0]["window_index"] == 1
            assert tail_preds[0]["is_partial"] is True
            assert tail_preds[0]["start"] == 5.0 and tail_preds[0]["end"] == 7.0

            final = tail_events[-1]
            assert final["status"] == "completed"
            df_data = final["results"]["deepfake_detection"]["data"]
            assert df_data["label"] == "FAKE"
            assert df_data["is_deepfake"] is True
            assert df_data["windows_processed"] == 2

    def test_incremental_failed_window_does_not_stop_subsequent_windows(self):
        df_mock = AsyncMock(side_effect=[
            RuntimeError("Transient window 0 failure"),
            DeepfakeDetectionResult(label="FAKE", confidence=0.95, is_deepfake=True),
            DeepfakeDetectionResult(label="GENUINE", confidence=0.88, is_deepfake=False),
        ])

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "inc-fail-cont"})
            assert ws.receive_json()["type"] == "session_started"

            ws.send_bytes(_pcm_chunk(5000))
            ws.send_bytes(_pcm_chunk(5000))
            ws.send_bytes(_pcm_chunk(2000))
            ws.send_json({"type": "end", "session_id": "inc-fail-cont"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "final_result":
                    break

            errors = [e for e in events if e["type"] == "error"]
            preds = [e for e in events if e["type"] == "prediction"]
            assert len(errors) == 1
            assert errors[0]["error_code"] == "INFERENCE_ERROR"
            assert errors[0]["window_index"] == 0
            assert len(preds) == 2
            assert [p["window_index"] for p in preds] == [1, 2]

            final = events[-1]
            assert final["status"] == "completed"
            df_data = final["results"]["deepfake_detection"]["data"]
            assert df_data["windows_processed"] == 2
            assert df_data["failed_windows"] == 1
            assert df_data["is_deepfake"] is True

    def test_incremental_disconnect_cancels_worker_and_cleans_session(self):
        async def slow_detect(*args, **kwargs):
            import asyncio
            await asyncio.sleep(0.2)
            return _mock_deepfake_result()

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", side_effect=slow_detect),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "inc-disc"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(5000))
            assert "inc-disc" in ws_unified._active_sessions

        assert "inc-disc" not in ws_unified._active_sessions

    def test_incremental_queue_backpressure_small_queue(self):
        async def delayed_detect(*args, **kwargs):
            import asyncio
            await asyncio.sleep(0.02)
            return _mock_deepfake_result()

        with (
            patch.object(settings, "ws_queue_maxsize", 1),
            patch("app.api.routes.ws_unified.deepfake_service.detect", side_effect=delayed_detect),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "inc-bp"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(15000))
            ws.send_json({"type": "end", "session_id": "inc-bp"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "final_result":
                    break

            preds = [e for e in events if e["type"] == "prediction"]
            assert len(preds) == 3
            assert events[-1]["status"] == "completed"


class TestUnifiedWSAudioValidationAndLimits:
    def test_unsupported_pcm_sample_rate_rejected_cleanly(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({
                "type": "start",
                "mode": "deepfake_detection",
                "session_id": "bad-sr-pcm",
                "config": {"audio_format": "pcm_s16le", "sample_rate": 12345},
            })
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "INVALID_SAMPLE_RATE"
        assert "bad-sr-pcm" not in ws_unified._active_sessions

    def test_subframe_pcm_input_rejected_as_invalid_pcm_data(self):
        with client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws:
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "subframe-1"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(b"\x00")
            ws.send_json({"type": "end", "session_id": "subframe-1"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "INVALID_PCM_DATA"
        assert "subframe-1" not in ws_unified._active_sessions

    def test_risk_assessment_pcm_duration_overflow(self):
        with (
            patch.object(settings, "ws_max_audio_duration_seconds", 1.0),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "risk_assessment", "session_id": "risk-dur-ovf"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(2000))
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "MAX_DURATION_EXCEEDED"
        assert "risk-dur-ovf" not in ws_unified._active_sessions

    def test_unknown_control_and_duplicate_start_do_not_terminate_session(self):
        df_mock = AsyncMock(return_value=_mock_deepfake_result())
        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "ctrl-ok"})
            assert ws.receive_json()["type"] == "session_started"

            ws.send_json({"type": "ping"})
            err1 = ws.receive_json()
            assert err1["type"] == "error"
            assert err1["error_code"] == "INVALID_CONTROL_MESSAGE"

            ws.send_json({"type": "start", "mode": "deepfake_detection"})
            err2 = ws.receive_json()
            assert err2["type"] == "error"
            assert err2["error_code"] == "INVALID_CONTROL_MESSAGE"

            ws.send_bytes(_pcm_chunk(200))
            ws.send_json({"type": "end", "session_id": "ctrl-ok"})
            assert ws.receive_json()["type"] == "processing"
            final = ws.receive_json()
            assert final["type"] == "final_result"
            assert final["status"] == "completed"


class TestUnifiedWSResultAggregation:
    def test_all_windows_fail_reports_failed_windows(self):
        df_mock = AsyncMock(side_effect=[
            RuntimeError("PellaV2 failure 0"),
            RuntimeError("PellaV2 failure 1"),
        ])
        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "agg-all-fail"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(10000))
            ws.send_json({"type": "end", "session_id": "agg-all-fail"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "final_result":
                    break

            final = events[-1]
            assert final["status"] == "failed"
            assert final["results"]["deepfake_detection"]["status"] == "failed"
            assert final["results"]["deepfake_detection"]["failed_windows"] == 2

    def test_genuine_plus_inconclusive_produces_inconclusive(self):
        df_mock = AsyncMock(side_effect=[
            DeepfakeDetectionResult(label="GENUINE", confidence=0.95, is_deepfake=False),
            DeepfakeDetectionResult(label="INCONCLUSIVE", confidence=0.50, is_deepfake=False),
        ])
        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "deepfake_detection", "session_id": "agg-inc"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(10000))
            ws.send_json({"type": "end", "session_id": "agg-inc"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "final_result":
                    break

            final = events[-1]
            assert final["status"] == "completed"
            df_data = final["results"]["deepfake_detection"]["data"]
            assert df_data["label"] == "INCONCLUSIVE"
            assert df_data["is_deepfake"] is False

    def test_combined_mode_retains_risk_assessment_when_all_deepfake_windows_fail(self):
        df_mock = AsyncMock(side_effect=[
            RuntimeError("PellaV2 failure 0"),
            RuntimeError("PellaV2 failure 1"),
        ])
        risk_mock = AsyncMock(return_value=_mock_risk_result())

        with (
            patch("app.api.routes.ws_unified.deepfake_service.detect", df_mock),
            patch("app.api.routes.ws_unified.risk_assessment_service.assess_audio", risk_mock),
            client.websocket_connect("/ws/analyze", headers=VALID_HEADERS) as ws,
        ):
            ws.send_json({"type": "start", "mode": "combined", "session_id": "agg-comb-df-fail"})
            assert ws.receive_json()["type"] == "session_started"
            ws.send_bytes(_pcm_chunk(7000))
            ws.send_json({"type": "end", "session_id": "agg-comb-df-fail"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "final_result":
                    break

            final = events[-1]
            assert final["status"] == "partial_success"
            assert final["results"]["deepfake_detection"]["status"] == "failed"
            assert final["results"]["deepfake_detection"]["failed_windows"] == 2
            assert final["results"]["risk_assessment"]["status"] == "completed"
            assert final["results"]["risk_assessment"]["data"]["risk_level"] == "LOW"

    def test_duplicate_window_index_deduplicated_and_conflict_reported(self):
        sess = ws_unified.UnifiedWSSession(
            session_id="dup-idx",
            request_id="req-dup-idx",
            mode="deepfake_detection",
        )
        sess.segment_predictions = [
            {"window_index": 1, "result": "GENUINE", "confidence": 0.95, "is_deepfake": False},
            {"window_index": 0, "result": "GENUINE", "confidence": 0.90, "is_deepfake": False},
            {"window_index": 0, "result": "FAKE", "confidence": 0.80, "is_deepfake": True},
        ]
        try:
            res, ok = ws_unified._aggregate_deepfake_segments(sess)
            assert ok is True
            assert res["data"]["windows_processed"] == 2
            assert [s["window_index"] for s in res["data"]["segments"]] == [0, 1]
            assert res["data"]["label"] == "FAKE"
            assert "conflicts" in res["data"]
        finally:
            sess.close()
