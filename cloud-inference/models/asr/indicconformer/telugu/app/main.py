"""AI4Bharat IndicConformer Telugu ASR Model Service."""

from contextlib import asynccontextmanager
import io
import logging
import os
import subprocess
import tempfile
import threading
import time
from typing import Optional

from fastapi import FastAPI, File, HTTPException, Response, UploadFile
import numpy as np
from pydantic import BaseModel
from scipy.signal import resample_poly
import soundfile as sf

logger = logging.getLogger("asr-te")
logging.basicConfig(level=logging.INFO)

MODEL_PATH = os.getenv(
    "ASR_TE_MODEL_PATH",
    "weights/indicconformer_stt_te_hybrid_rnnt_large.nemo",
)
MODEL_ID = os.getenv("ASR_TE_MODEL_ID", "ai4bharat/indicconformer_stt_te_hybrid_rnnt_large")
MODEL_VERSION = os.getenv("ASR_TE_MODEL_VERSION", "indicconformer-te-large-v1")
IS_MOCK = os.getenv("ASR_TE_USE_MOCK", "false").lower() == "true"
TARGET_SAMPLE_RATE = 16000

_model = None
_model_state = "mock" if IS_MOCK else "loading"
_load_error: Optional[str] = None
_inference_lock = threading.Lock()


def _load_model() -> None:
    global _model, _model_state, _load_error
    if IS_MOCK:
        _model_state = "mock"
        logger.warning("ASR_TE_USE_MOCK=true: running in explicit mock mode.")
        return

    _model_state = "loading"
    _load_error = None

    if not os.path.exists(MODEL_PATH):
        _model_state = "failed"
        _load_error = "Telugu IndicConformer checkpoint not found."
        logger.error("Checkpoint missing at %s", MODEL_PATH)
        return

    try:
        import torch
        import nemo.collections.asr as nemo_asr

        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        logger.info("Loading Telugu IndicConformer from %s on %s...", MODEL_PATH, device)
        model = nemo_asr.models.ASRModel.restore_from(restore_path=MODEL_PATH, map_location=device)
        model.freeze()
        model = model.to(device)
        _model = model
        _model_state = "ready"
        logger.info("Telugu IndicConformer model loaded and ready.")
    except Exception as exc:
        _model = None
        _model_state = "failed"
        _load_error = f"Failed to load Telugu IndicConformer model: {type(exc).__name__}"
        logger.exception("Error loading Telugu IndicConformer model")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    loader_thread = threading.Thread(target=_load_model, daemon=True)
    loader_thread.start()
    yield


app = FastAPI(
    title="IndicConformer Telugu ASR Service",
    version="0.2.0",
    description="Containerized ASR model service serving Telugu IndicConformer checkpoint",
    lifespan=lifespan,
)


class ASRResponse(BaseModel):
    status: str
    text: str | None
    language: str
    model_id: str = MODEL_ID
    model_version: str = MODEL_VERSION
    model_revision: Optional[str] = "v1"
    latency_ms: float


class ASRHealthResponse(BaseModel):
    status: str
    ready: bool
    model_state: str
    service: str
    target_language: str
    model_id: str
    model_version: str
    artifact_found: bool
    is_mock: bool
    error: Optional[str] = None


def _decode_to_16k_mono(audio_bytes: bytes) -> np.ndarray:
    """Decode arbitrary audio bytes to 16kHz mono float32 numpy array."""
    try:
        data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32", always_2d=False)
    except Exception:
        with tempfile.NamedTemporaryFile(suffix=".bin") as src, tempfile.NamedTemporaryFile(suffix=".wav") as dst:
            src.write(audio_bytes)
            src.flush()
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    src.name,
                    "-ar",
                    str(TARGET_SAMPLE_RATE),
                    "-ac",
                    "1",
                    "-f",
                    "wav",
                    dst.name,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if proc.returncode != 0:
                raise ValueError("Unsupported or corrupted audio payload")
            data, sr = sf.read(dst.name, dtype="float32", always_2d=False)

    if data.ndim > 1:
        data = np.mean(data, axis=1)

    if data.size == 0:
        raise ValueError("Decoded audio is empty")

    if sr != TARGET_SAMPLE_RATE:
        gcd = int(np.gcd(sr, TARGET_SAMPLE_RATE))
        data = resample_poly(data, TARGET_SAMPLE_RATE // gcd, sr // gcd).astype(np.float32)

    return data


def _run_inference(audio_bytes: bytes) -> str:
    samples = _decode_to_16k_mono(audio_bytes)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp_wav:
        sf.write(tmp_wav.name, samples, TARGET_SAMPLE_RATE, subtype="PCM_16")
        with _inference_lock:
            result = _model.transcribe([tmp_wav.name], language_id="te")
    if isinstance(result, tuple):
        result = result[0]
    if not result:
        return ""
    text = result[0]
    return text.strip() if isinstance(text, str) else str(text).strip()


@app.get("/health", response_model=ASRHealthResponse)
async def health(response: Response):
    ready = _model_state in ("ready", "mock")
    if _model_state == "loading":
        status_str = "loading"
        response.status_code = 503
    elif _model_state == "failed":
        status_str = "error"
        response.status_code = 503
    else:
        status_str = "ok"

    return ASRHealthResponse(
        status=status_str,
        ready=ready,
        model_state=_model_state,
        service="model-asr-te",
        target_language="te",
        model_id=MODEL_ID,
        model_version=MODEL_VERSION,
        artifact_found=os.path.exists(MODEL_PATH),
        is_mock=IS_MOCK,
        error=_load_error,
    )


@app.post("/transcribe", response_model=ASRResponse)
async def transcribe(file: UploadFile = File(...)):
    start = time.perf_counter()
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty audio payload")

    if IS_MOCK:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        return ASRResponse(
            status="success",
            text="దయచేసి మీ బ్యాంక్ వివరాలను తనిఖీ చేయండి.",
            language="te",
            model_id=MODEL_ID,
            model_version=MODEL_VERSION,
            model_revision="v1",
            latency_ms=elapsed_ms,
        )

    if _model_state != "ready" or _model is None:
        raise HTTPException(
            status_code=503,
            detail=_load_error or "Telugu IndicConformer model is still loading.",
        )

    try:
        transcript = _run_inference(content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Telugu ASR inference failed")
        raise HTTPException(status_code=500, detail=f"Inference failed: {type(exc).__name__}") from exc

    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    return ASRResponse(
        status="success",
        text=transcript,
        language="te",
        model_id=MODEL_ID,
        model_version=MODEL_VERSION,
        model_revision="v1",
        latency_ms=elapsed_ms,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8312)
