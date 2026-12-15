"""Security tests for AUD-01, AUD-08, and AUD-15."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.main import app


class TestAUD01ConfigSecurity:
    def test_production_rejects_missing_api_key(self):
        with pytest.raises(ValidationError):
            Settings(environment="production", api_key="")

    def test_production_rejects_whitespace_api_key(self):
        with pytest.raises(ValidationError):
            Settings(environment="production", api_key="   ")

    def test_production_rejects_placeholder_api_key(self):
        with pytest.raises(ValidationError):
            Settings(environment="production", api_key="replace-me-for-local-testing")

    def test_production_accepts_valid_api_key(self):
        s = Settings(environment="production", api_key="prod-strong-random-key-12345")
        assert s.api_key == "prod-strong-random-key-12345"

    def test_development_allows_empty_default(self):
        s = Settings(environment="development", api_key="")
        assert s.environment == "development"


class TestAUD08WebSocketAuth:
    def test_ws_analyze_rejects_missing_header(self):
        client = TestClient(app)
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/analyze"):
                pass

    def test_ws_analyze_rejects_invalid_header(self):
        client = TestClient(app)
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/analyze", headers={"X-API-Key": "wrong-key"}):
                pass

    def test_ws_v1_analyze_rejects_missing_header(self):
        client = TestClient(app)
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/v1/analyze"):
                pass

    def test_ws_v1_analyze_rejects_invalid_header(self):
        client = TestClient(app)
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/v1/analyze", headers={"X-API-Key": "wrong-key"}):
                pass

    def test_ws_v1_analyze_rejects_query_param_only(self):
        client = TestClient(app)
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/v1/analyze?api_key={settings.api_key}"):
                pass


class TestAUD15BoundedPayload:
    def test_below_and_exact_limit_payloads_accepted(self, monkeypatch):
        monkeypatch.setattr(settings, "api_key", "test-valid-key")
        monkeypatch.setattr(settings, "max_audio_bytes", 16)
        client = TestClient(app)

        with patch("app.api.routes.analyze.analyze_audio", new_callable=AsyncMock) as mock_inf:
            mock_inf.return_value = {"status": "success"}
            for size in (8, 16):
                resp = client.post(
                    "/v1/analyze",
                    headers={"X-API-Key": "test-valid-key"},
                    files={"file": ("test.wav", b"0" * size, "audio/wav")},
                )
                assert resp.status_code != 413

    def test_oversized_payload_rejected_with_413_before_inference(self, monkeypatch):
        monkeypatch.setattr(settings, "api_key", "test-valid-key")
        monkeypatch.setattr(settings, "max_audio_bytes", 16)
        client = TestClient(app)

        with patch("app.api.routes.analyze.analyze_audio", new_callable=AsyncMock) as mock_inf:
            resp = client.post(
                "/v1/analyze",
                headers={"X-API-Key": "test-valid-key"},
                files={"file": ("test.wav", b"0" * 17, "audio/wav")},
            )
            assert resp.status_code == 413
            mock_inf.assert_not_awaited()
