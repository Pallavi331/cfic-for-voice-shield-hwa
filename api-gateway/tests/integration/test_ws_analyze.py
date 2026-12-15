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


def test_ws_v1_incremental_prediction_before_end():
    client = TestClient(app)
    pcm_5s = _make_pcm(5.0)

    with patch("app.services.streaming_session.cfic_client.run_inference", new_callable=AsyncMock) as mock_inf:
        mock_inf.return_value = _mock_inference_response(0, "GENUINE", 0.96)

        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
            ws.send_json({"type": "start", "session_id": "v1_pre_end"})
            assert ws.receive_json()["type"] == "ready"

            ws.send_bytes(pcm_5s)
            w_recv = ws.receive_json()
            pred = ws.receive_json()
            prog = ws.receive_json()

            assert w_recv["type"] == "window_received"
            assert pred["type"] == "prediction"
            assert pred["window_index"] == 0
            assert prog["type"] == "progress"
            assert prog["windows_completed"] == 1

            ws.send_json({"type": "end"})
            completed = ws.receive_json()
            assert completed["type"] == "completed"
            assert completed["windows_processed"] == 1


def test_ws_v1_failed_window_continues_subsequent_windows():
    client = TestClient(app)
    pcm_10s = _make_pcm(10.0)

    with patch("app.services.streaming_session.cfic_client.run_inference", new_callable=AsyncMock) as mock_inf:
        mock_inf.side_effect = [
            RuntimeError("Downstream timeout on window 0"),
            _mock_inference_response(1, "FAKE", 0.94),
        ]

        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
            ws.send_json({"type": "start", "session_id": "v1_fail_cont"})
            assert ws.receive_json()["type"] == "ready"

            ws.send_bytes(pcm_10s)
            ws.send_json({"type": "end"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "completed":
                    break

            errors = [e for e in events if e["type"] == "error"]
            preds = [e for e in events if e["type"] == "prediction"]
            assert len(errors) == 1
            assert errors[0]["error_code"] == "INFERENCE_ERROR"
            assert len(preds) == 1
            assert preds[0]["window_index"] == 1
            assert events[-1]["windows_processed"] == 1


def test_ws_v1_invalid_numeric_start_config():
    from app.services.streaming_session import session_manager

    client = TestClient(app)
    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
        ws.send_json({"type": "start", "session_id": "bad_cfg", "sample_rate": "not-an-int"})
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["error_code"] == "INVALID_CONFIG"
    assert session_manager.active_count() == 0


def test_ws_v1_empty_chunk_rejected_and_cleaned():
    from app.services.streaming_session import session_manager

    client = TestClient(app)
    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
        ws.send_json({"type": "start", "session_id": "empty_chk"})
        assert ws.receive_json()["type"] == "ready"
        ws.send_bytes(b"")
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["error_code"] == "EMPTY_CHUNK"
    assert session_manager.active_count() == 0


def test_ws_v1_concurrent_session_limit_and_race():
    import asyncio
    from app.core.config import settings
    from app.services.streaming_session import MaxSessionsExceededError, session_manager

    # 1. Atomic concurrent create_session race test
    async def race_check():
        with patch.object(settings, "ws_max_concurrent_sessions", 1):
            r1, r2 = await asyncio.gather(
                session_manager.create_session("race_1", 16000, 1, "pcm_s16le", 5.0),
                session_manager.create_session("race_2", 16000, 1, "pcm_s16le", 5.0),
                return_exceptions=True,
            )
            errors = [r for r in (r1, r2) if isinstance(r, MaxSessionsExceededError)]
            assert len(errors) == 1
            await session_manager.remove_session("race_1")
            await session_manager.remove_session("race_2")

    asyncio.run(race_check())

    # 2. WebSocket endpoint enforcement
    client = TestClient(app)
    with patch.object(settings, "ws_max_concurrent_sessions", 1):
        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws1:
            ws1.send_json({"type": "start", "session_id": "lim_1"})
            assert ws1.receive_json()["type"] == "ready"

            with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws2:
                ws2.send_json({"type": "start", "session_id": "lim_2"})
                err = ws2.receive_json()
                assert err["type"] == "error"
                assert err["error_code"] == "MAX_SESSIONS_EXCEEDED"

            ws1.send_json({"type": "end"})
            assert ws1.receive_json()["type"] == "completed"
    assert session_manager.active_count() == 0


def test_ws_v1_unknown_control_and_duplicate_start():
    client = TestClient(app)
    with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
        ws.send_json({"type": "start", "session_id": "ctrl_v1"})
        assert ws.receive_json()["type"] == "ready"

        ws.send_json({"type": "unknown_cmd"})
        err1 = ws.receive_json()
        assert err1["type"] == "error"
        assert err1["error_code"] == "INVALID_CONTROL_MESSAGE"

        ws.send_json({"type": "start", "session_id": "ctrl_v1"})
        err2 = ws.receive_json()
        assert err2["type"] == "error"
        assert err2["error_code"] == "INVALID_CONTROL_MESSAGE"

        ws.send_json({"type": "end"})
        completed = ws.receive_json()
        assert completed["type"] == "completed"


def test_ws_v1_mid_stream_idle_timeout_closes_1008():
    from starlette.websockets import WebSocketDisconnect
    from app.core.config import settings
    from app.services.streaming_session import session_manager

    client = TestClient(app)
    with patch.object(settings, "ws_idle_timeout_seconds", 0.05):
        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
            ws.send_json({"type": "start", "session_id": "idle_v1"})
            assert ws.receive_json()["type"] == "ready"
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error_code"] == "IDLE_TIMEOUT"
            try:
                ws.receive_json()
                assert False, "Expected WebSocketDisconnect(1008)"
            except WebSocketDisconnect as exc:
                assert exc.code == 1008
    assert session_manager.active_count() == 0


def test_ws_v1_all_windows_fail():
    client = TestClient(app)
    pcm_10s = _make_pcm(10.0)

    with patch("app.services.streaming_session.cfic_client.run_inference", new_callable=AsyncMock) as mock_inf:
        mock_inf.side_effect = [
            RuntimeError("Failure on window 0"),
            RuntimeError("Failure on window 1"),
        ]

        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
            ws.send_json({"type": "start", "session_id": "v1_all_fail"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(pcm_10s)
            ws.send_json({"type": "end"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "completed":
                    break

            errors = [e for e in events if e["type"] == "error"]
            assert len(errors) == 2
            completed = events[-1]
            assert completed["global_result"] == "inconclusive"
            assert completed["windows_processed"] == 0
            assert completed["processing_metadata"]["status"] == "all_windows_failed"
            assert completed["processing_metadata"]["failed_windows"] == 2


def test_ws_v1_partial_failure_fake_confidence_not_inflated_by_genuine():
    client = TestClient(app)
    pcm_15s = _make_pcm(15.0)
    fake_resp = _mock_inference_response(1, "FAKE", 0.65)
    fake_resp["spoof"]["prediction"] = "FAKE"
    genuine_resp = _mock_inference_response(2, "GENUINE", 0.99)
    genuine_resp["spoof"]["prediction"] = "GENUINE"

    with patch("app.services.streaming_session.cfic_client.run_inference", new_callable=AsyncMock) as mock_inf:
        mock_inf.side_effect = [
            RuntimeError("Failure on window 0"),
            fake_resp,
            genuine_resp,
        ]

        with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": settings.api_key}) as ws:
            ws.send_json({"type": "start", "session_id": "v1_partial_conf"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(pcm_15s)
            ws.send_json({"type": "end"})

            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg["type"] == "completed":
                    break

            completed = events[-1]
            assert completed["global_result"] == "FAKE"
            assert completed["global_confidence"] == 0.65
            assert completed["windows_processed"] == 2
            assert completed["processing_metadata"]["status"] == "partial_success"
            assert completed["processing_metadata"]["failed_windows"] == 1


def test_ws_v1_duplicate_window_index_deduplicated():
    import asyncio
    from app.services.audio_window_buffer import AudioWindowBuffer
    from app.services.streaming_session import StreamingSession, build_completion_payload

    buf = AudioWindowBuffer(sample_rate=16000, channels=1)
    sess = StreamingSession(
        session_id="dup_idx_v1",
        request_id="req_dup_idx_v1",
        buffer=buf,
        queue=asyncio.Queue(),
    )
    sess.chunk_responses = [
        _mock_inference_response(0, "GENUINE", 0.90),
        _mock_inference_response(0, "FAKE", 0.72),
    ]
    sess.segment_predictions = [
        {"window_index": 0, "result": "genuine", "confidence": 0.90},
        {"window_index": 0, "result": "spoof", "confidence": 0.72},
    ]

    payload = build_completion_payload(sess)
    assert payload["windows_processed"] == 1
    assert len(payload["segments"]) == 1
    assert "conflicts" in payload["processing_metadata"]


def test_ws_v1_conflicting_genuine_and_inconclusive_downgrades_to_inconclusive():
    import asyncio
    from app.services.audio_window_buffer import AudioWindowBuffer
    from app.services.streaming_session import StreamingSession, build_completion_payload

    buf = AudioWindowBuffer(sample_rate=16000, channels=1)
    sess = StreamingSession(
        session_id="conflict_gen_inc",
        request_id="req_conflict_gen_inc",
        buffer=buf,
        queue=asyncio.Queue(),
    )
    c_genuine = _mock_inference_response(0, "GENUINE", 0.95)
    c_genuine["spoof"]["prediction"] = "GENUINE"
    c_genuine["rias"]["risk_level"] = "LOW"

    c_inc = _mock_inference_response(0, "INCONCLUSIVE", 0.50)
    c_inc["spoof"]["prediction"] = "INCONCLUSIVE"
    c_inc["rias"]["risk_level"] = "LOW"

    sess.chunk_responses = [c_genuine, c_inc]
    sess.segment_predictions = [
        {"window_index": 0, "result": "genuine", "confidence": 0.95},
        {"window_index": 0, "result": "inconclusive", "confidence": 0.50},
    ]

    payload = build_completion_payload(sess)
    assert payload["windows_processed"] == 1
    assert payload["global_result"] == "INCONCLUSIVE"
    assert payload["segments"][0]["result"] == "inconclusive"
    assert payload["segments"][0]["conflict"] is True
    assert "conflicts" in payload["processing_metadata"]
