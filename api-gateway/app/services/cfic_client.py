"""Async client communicating with Cloud Inference and downstream model services."""

import time
from typing import Any
import httpx
from app.core.config import settings


class CFICInferenceClient:
    """Communicates with the Cloud Inference Orchestrator subsystem."""

    def __init__(
        self,
        cloud_inference_url: str | None = None,
        timeout: float | None = None,
    ):
        raw_url = cloud_inference_url if cloud_inference_url is not None else settings.cloud_inference_url
        self.base_url = raw_url.rstrip("/") if raw_url else ""
        self.timeout = timeout if timeout is not None else settings.cloud_inference_timeout

    async def run_inference(
        self,
        audio: bytes,
        filename: str = "audio.wav",
        content_type: str = "audio/wav",
        request_id: str | None = None,
        chunk_index: int = 0,
        timestamp_start_s: float = 0.0,
        timestamp_end_s: float = 5.0,
        skip_spoof: bool = False,
    ) -> dict[str, Any]:
        """Dispatch audio chunk to Cloud Inference Orchestrator for full model processing.
        
        Returns unified dictionary with:
        - status: 'success' | 'inconclusive' | 'error' | 'timeout' | 'not_configured'
        - spoof: {'prediction': str, 'score': float, 'model': str, 'status': str, 'latency_ms': float}
        - transcription: {'text': str, 'language': str, 'model': str, 'status': str, 'latency_ms': float}
        - lid: {'language': str, 'confidence': float}
        - rias: {'risk_level': str, 'status': str, 'failure_reason': str, 'latency_ms': float}
        - latency_ms: float
        """
        start = time.perf_counter()

        if not self.base_url:
            return {
                "status": "not_configured",
                "error": "Cloud inference service URL is not configured",
                "spoof": {"status": "not_configured", "prediction": None, "score": None, "latency_ms": 0.0},
                "transcription": {"status": "not_configured", "text": None, "language": None, "latency_ms": 0.0},
                "lid": {"status": "not_configured", "language": None},
                "rias": {"status": "not_configured", "risk_level": "INCONCLUSIVE", "latency_ms": 0.0},
                "latency_ms": 0.0,
            }

        endpoint = f"{self.base_url}/v1/inference"
        files = {"file": (filename, audio, content_type)}
        form_data = {
            "session_id": request_id or "",
            "chunk_index": str(chunk_index),
            "timestamp_start_s": str(timestamp_start_s),
            "timestamp_end_s": str(timestamp_end_s),
        }
        if skip_spoof:
            form_data["skip_spoof"] = "true"
        headers = {"X-Request-ID": request_id} if request_id else {}

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(endpoint, files=files, data=form_data, headers=headers)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)

                if resp.status_code != 200:
                    return {
                        "status": "error",
                        "error": f"Cloud inference returned HTTP {resp.status_code}: {resp.text[:100]}",
                        "spoof": {"status": "error", "prediction": None, "score": None, "latency_ms": elapsed_ms},
                        "transcription": {"status": "error", "text": None, "language": None, "latency_ms": elapsed_ms},
                        "lid": {"status": "error", "language": None},
                        "rias": {"status": "error", "risk_level": "INCONCLUSIVE", "latency_ms": elapsed_ms},
                        "latency_ms": elapsed_ms,
                    }

                data = resp.json()
                data["latency_ms"] = elapsed_ms
                return data
        except httpx.TimeoutException:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "timeout",
                "error": "Cloud inference request timed out",
                "spoof": {"status": "timeout", "prediction": None, "score": None, "latency_ms": elapsed_ms},
                "transcription": {"status": "timeout", "text": None, "language": None, "latency_ms": elapsed_ms},
                "lid": {"status": "timeout", "language": None},
                "rias": {"status": "timeout", "risk_level": "INCONCLUSIVE", "latency_ms": elapsed_ms},
                "latency_ms": elapsed_ms,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "error",
                "error": f"Cloud inference request failed: {type(exc).__name__}",
                "spoof": {"status": "error", "prediction": None, "score": None, "latency_ms": elapsed_ms},
                "transcription": {"status": "error", "text": None, "language": None, "latency_ms": elapsed_ms},
                "lid": {"status": "error", "language": None},
                "rias": {"status": "error", "risk_level": "INCONCLUSIVE", "latency_ms": elapsed_ms},
                "latency_ms": elapsed_ms,
            }


class LegacyPellaClient:
    """Downstream client for legacy PellaV2 detector (preserved for test compatibility)."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        raw_url = base_url if base_url is not None else settings.pella_base_url
        self.base_url = raw_url.rstrip("/") if raw_url else ""
        self.timeout = timeout if timeout is not None else settings.request_timeout_seconds

    async def predict(
        self, audio: bytes, filename: str = "audio.wav", content_type: str = "audio/wav"
    ) -> dict[str, Any]:
        start = time.perf_counter()
        if not self.base_url:
            return {
                "status": "not_configured",
                "prediction": None,
                "score": None,
                "model_version": None,
                "error": "Pella service URL is not configured",
                "latency_ms": 0.0,
            }

        endpoint = f"{self.base_url}/predict"
        files = {"file": (filename, audio, content_type)}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(endpoint, files=files)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                if response.status_code != 200:
                    return {
                        "status": "error",
                        "prediction": None,
                        "score": None,
                        "model_version": None,
                        "error": f"Upstream error HTTP {response.status_code}",
                        "latency_ms": elapsed_ms,
                    }
                data = response.json()
                return {
                    "status": "success",
                    "prediction": data.get("prediction"),
                    "score": data.get("score"),
                    "model_version": data.get("model_version", "pellav2-unknown"),
                    "error": None,
                    "latency_ms": elapsed_ms,
                }
        except httpx.TimeoutException:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "timeout",
                "prediction": None,
                "score": None,
                "model_version": None,
                "error": "Pella request timed out",
                "latency_ms": elapsed_ms,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "error",
                "prediction": None,
                "score": None,
                "model_version": None,
                "error": f"Pella request failed: {type(exc).__name__}",
                "latency_ms": elapsed_ms,
            }


class LegacyTranscriptionClient:
    """Downstream client for legacy transcription service (preserved for test compatibility)."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        raw_url = base_url if base_url is not None else settings.transcription_base_url
        self.base_url = raw_url.rstrip("/") if raw_url else ""
        self.timeout = timeout if timeout is not None else settings.request_timeout_seconds

    async def transcribe(
        self, audio: bytes, filename: str = "audio.wav", content_type: str = "audio/wav"
    ) -> dict[str, Any]:
        start = time.perf_counter()
        if len(audio) < 100:
            return {
                "status": "skipped",
                "text": "",
                "language": None,
                "model_version": None,
                "error": None,
                "latency_ms": 0.0,
            }

        if settings.groq_api_key:
            return await self._transcribe_groq(audio, filename, content_type, start)

        if not self.base_url:
            return {
                "status": "not_configured",
                "text": None,
                "language": None,
                "model_version": None,
                "error": "Transcription service URL is not configured",
                "latency_ms": 0.0,
            }

        endpoint = f"{self.base_url}/transcribe"
        files = {"file": (filename, audio, content_type)}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(endpoint, files=files)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                if response.status_code != 200:
                    return {
                        "status": "error",
                        "text": None,
                        "language": None,
                        "model_version": None,
                        "error": f"Upstream error HTTP {response.status_code}",
                        "latency_ms": elapsed_ms,
                    }
                data = response.json()
                return {
                    "status": "success",
                    "text": data.get("text"),
                    "language": data.get("language"),
                    "model_version": data.get("model_version", "transcription-unknown"),
                    "error": None,
                    "latency_ms": elapsed_ms,
                }
        except httpx.TimeoutException:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "timeout",
                "text": None,
                "language": None,
                "model_version": None,
                "error": "Transcription request timed out",
                "latency_ms": elapsed_ms,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "error",
                "text": None,
                "language": None,
                "model_version": None,
                "error": f"Transcription request failed: {type(exc).__name__}",
                "latency_ms": elapsed_ms,
            }

    async def _transcribe_groq(
        self, audio: bytes, filename: str, content_type: str, start: float
    ) -> dict[str, Any]:
        endpoint = "https://api.groq.com/openai/v1/audio/transcriptions"
        headers = {"Authorization": f"Bearer {settings.groq_api_key}"}
        files = {"file": (filename, audio, content_type)}
        data = {"model": settings.asr_api_model, "response_format": "verbose_json"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(endpoint, headers=headers, files=files, data=data)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                if response.status_code != 200:
                    return {
                        "status": "error",
                        "text": None,
                        "language": None,
                        "model_version": settings.asr_api_model,
                        "error": f"Groq ASR HTTP {response.status_code}",
                        "latency_ms": elapsed_ms,
                    }
                body = response.json()
                return {
                    "status": "success",
                    "text": body.get("text", ""),
                    "language": body.get("language"),
                    "model_version": settings.asr_api_model,
                    "error": None,
                    "latency_ms": elapsed_ms,
                }
        except httpx.TimeoutException:
            return {
                "status": "timeout",
                "text": None,
                "language": None,
                "model_version": settings.asr_api_model,
                "error": "Groq ASR request timed out",
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }
        except Exception as exc:
            return {
                "status": "error",
                "text": None,
                "language": None,
                "model_version": settings.asr_api_model,
                "error": f"Groq ASR failed: {type(exc).__name__}",
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }


cfic_client = CFICInferenceClient()
