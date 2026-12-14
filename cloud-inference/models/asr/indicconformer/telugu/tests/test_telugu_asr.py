"""Tests for Telugu IndicConformer ASR service."""

import importlib.util
from pathlib import Path
import sys
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parents[1]
APP_PATH = SERVICE_DIR / "app" / "main.py"


def _load_app_module():
    spec = importlib.util.spec_from_file_location("te_asr_main", APP_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["te_asr_main"] = module
    spec.loader.exec_module(module)
    return module


def test_default_not_mock_and_missing_weights_fails(monkeypatch):
    monkeypatch.delenv("ASR_TE_USE_MOCK", raising=False)
    monkeypatch.setenv("ASR_TE_MODEL_PATH", str(SERVICE_DIR / "weights" / "nonexistent.nemo"))
    mod = _load_app_module()
    assert mod.IS_MOCK is False

    mod._load_model()
    assert mod._model_state == "failed"

    client = TestClient(mod.app)
    health_res = client.get("/health")
    assert health_res.status_code == 503
    body = health_res.json()
    assert body["ready"] is False
    assert body["is_mock"] is False
    assert body["model_state"] == "failed"

    tr_res = client.post("/transcribe", files={"file": ("test.wav", b"RIFF0000WAVEfmt ", "audio/wav")})
    assert tr_res.status_code == 503


def test_empty_audio_returns_400(monkeypatch):
    monkeypatch.delenv("ASR_TE_USE_MOCK", raising=False)
    mod = _load_app_module()
    client = TestClient(mod.app)
    res = client.post("/transcribe", files={"file": ("empty.wav", b"", "audio/wav")})
    assert res.status_code == 400
