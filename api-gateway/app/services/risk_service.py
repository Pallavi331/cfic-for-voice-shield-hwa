"""Application-level conversational risk assessment service (internal RIAS-Gemma integration).

Evaluates conversational transcripts via the internal model-rias-gemma microservice
to produce a strict categorical risk: LOW, MEDIUM, or HIGH.
"""

from collections import OrderedDict
import json
import time
from typing import Any
import httpx
from app.core.config import settings
from app.schemas.analysis import RiskLevel
from app.services.pii_redactor import redact_pii

_MAX_SESSIONS = 500
_MAX_CONTEXT_CHUNKS = 3


class RiskService:
    """Service governing semantic fraud risk assessment via internal RIAS-Gemma."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float | None = None,
    ):
        raw_url = base_url if base_url is not None else settings.rias_service_url
        self.base_url = raw_url.rstrip("/") if raw_url else ""
        self.timeout = timeout if timeout is not None else settings.rias_timeout_seconds
        self._session_history: OrderedDict[str, list[str]] = OrderedDict()

    def _with_rolling_context(self, session_id: str | None, redacted_text: str) -> str:
        """Prepend up to 2 prior redacted chunks for the same session to catch split sentences."""
        if not session_id:
            return redacted_text
        history = self._session_history.pop(session_id, [])
        combined = " ".join([*history[-(_MAX_CONTEXT_CHUNKS - 1) :], redacted_text])
        history.append(redacted_text)
        self._session_history[session_id] = history[-_MAX_CONTEXT_CHUNKS:]
        if len(self._session_history) > _MAX_SESSIONS:
            self._session_history.popitem(last=False)
        return combined

    async def assess_transcript(
        self,
        transcript: str,
        language: str = "en",
        session_id: str | None = None,
        chunk_index: int = 0,
        base_url: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Assess transcript risk via the internal RIAS-Gemma microservice (/v1/assess).

        Safety Guarantee:
        If the RIAS-Gemma call fails, times out, or produces unparseable/unknown risk levels,
        this function returns status='error' or 'timeout' and risk_level=None. It NEVER assumes LOW.
        """
        start = time.perf_counter()

        clean_text = (transcript or "").strip()
        if not clean_text:
            return {
                "status": "skipped",
                "risk_level": None,
                "reason": "Empty transcript",
                "error": None,
                "latency_ms": 0.0,
            }

        # Save tokens/neurons on trivial utterances (< 3 words)
        if len(clean_text.split()) < 3:
            return {
                "status": "success",
                "risk_level": RiskLevel.LOW,
                "reason": "Utterance too short for fraud intent",
                "error": None,
                "latency_ms": 0.0,
            }

        api_key = settings.llm_api_key or settings.groq_api_key
        if api_key and base_url is None:
            contextual_text = self._with_rolling_context(session_id, redact_pii(clean_text))
            return await self._assess_via_api(contextual_text, api_key, start)

        url = (base_url if base_url is not None else self.base_url).rstrip("/")
        to = timeout if timeout is not None else self.timeout

        if not url:
            return {
                "status": "not_configured",
                "risk_level": None,
                "reason": None,
                "error": "RIAS-Gemma service URL is not configured",
                "latency_ms": 0.0,
            }

        endpoint = f"{url}/v1/assess"
        payload = {
            "job_id": session_id or "unknown",
            "chunk_index": chunk_index,
            "language": language,
            "transcript": clean_text,
        }

        try:
            async with httpx.AsyncClient(timeout=to) as client:
                response = await client.post(endpoint, json=payload)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)

                if response.status_code != 200:
                    return {
                        "status": "error",
                        "risk_level": None,
                        "reason": None,
                        "error": f"RIAS-Gemma returned HTTP {response.status_code}",
                        "latency_ms": elapsed_ms,
                    }

                data = response.json()
                raw_risk = str(data.get("risk_level") or "").upper()
                if raw_risk not in ("LOW", "MEDIUM", "HIGH"):
                    return {
                        "status": "error",
                        "risk_level": None,
                        "reason": None,
                        "error": data.get("failure_reason") or f"Invalid risk_level from RIAS-Gemma: {raw_risk}",
                        "latency_ms": elapsed_ms,
                    }

                return {
                    "status": "success",
                    "risk_level": RiskLevel(raw_risk),
                    "reason": data.get("reason") or f"RIAS-Gemma classified risk as {raw_risk}",
                    "error": None,
                    "latency_ms": elapsed_ms,
                }
        except httpx.TimeoutException:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "timeout",
                "risk_level": None,
                "reason": None,
                "error": "RIAS-Gemma request timed out",
                "latency_ms": elapsed_ms,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "error",
                "risk_level": None,
                "reason": None,
                "error": f"RIAS-Gemma request failed: {type(exc).__name__}",
                "latency_ms": elapsed_ms,
            }

    async def _assess_via_api(
        self, redacted_text: str, api_key: str, start: float
    ) -> dict[str, Any]:
        endpoint = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"}
        payload = {
            "model": settings.llm_model,
            "temperature": 0,
            "max_tokens": 60,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        'Classify call transcript fraud risk as LOW, MEDIUM, or HIGH. '
                        'Reply ONLY with JSON: {"risk_level":"LOW|MEDIUM|HIGH","reason":"<10 words>"}'
                    ),
                },
                {"role": "user", "content": redacted_text},
            ],
        }
        try:
            async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
                response = await client.post(endpoint, headers=headers, json=payload)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                if response.status_code != 200:
                    return {
                        "status": "error",
                        "risk_level": None,
                        "reason": None,
                        "error": f"LLM API returned HTTP {response.status_code}",
                        "latency_ms": elapsed_ms,
                    }
                content = response.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                raw_risk = str(parsed.get("risk_level") or "").upper()
                if raw_risk not in ("LOW", "MEDIUM", "HIGH"):
                    return {
                        "status": "error",
                        "risk_level": None,
                        "reason": None,
                        "error": f"Invalid risk_level from LLM API: {raw_risk}",
                        "latency_ms": elapsed_ms,
                    }
                return {
                    "status": "success",
                    "risk_level": RiskLevel(raw_risk),
                    "reason": parsed.get("reason") or f"Classified risk as {raw_risk}",
                    "error": None,
                    "latency_ms": elapsed_ms,
                }
        except httpx.TimeoutException:
            return {
                "status": "timeout",
                "risk_level": None,
                "reason": None,
                "error": "LLM API request timed out",
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }
        except Exception as exc:
            return {
                "status": "error",
                "risk_level": None,
                "reason": None,
                "error": f"LLM API request failed: {type(exc).__name__}",
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }


risk_service = RiskService()
