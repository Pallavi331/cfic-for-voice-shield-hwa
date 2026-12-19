# Fast API-Based Transcription & Risk Assessment

This document summarizes the low-latency API pipeline added to `api-gateway` for speech transcription (ASR) and conversational fraud risk assessment (RIAS).

## 1. End-to-End Flow

```text
Audio (5s window)
  ├──► PellaV2 (Acoustic Deepfake: FAKE / GENUINE)
  └──► Groq Whisper API (whisper-large-v3-turbo)
         │
         ▼
   PII Redaction (in-memory regex: [EMAIL], [NUMBER], [CODE])
         │
         ▼
   Rolling Context (last 3 redacted chunks per session_id)
         │
         ▼
   Groq LLM API (llama-3.1-8b-instant, max_tokens=60, JSON)
         │
         ▼
   DecisionEngine (combines Acoustic + RIAS into final verdict)
```

## 2. Files Changed / Added

- `api-gateway/app/services/pii_redactor.py`: Masks emails, 10–19 digit phone/card/account numbers, and 4–8 digit OTPs/codes in RAM before any text leaves `api-gateway`.
- `api-gateway/app/services/cfic_client.py`: `LegacyTranscriptionClient.transcribe()` skips empty/tiny audio (`< 100` bytes) and calls Groq's `whisper-large-v3-turbo` when `CFIC_GROQ_API_KEY` is set.
- `api-gateway/app/services/risk_service.py`: `RiskService.assess_transcript()`:
  - Skips trivial utterances (`< 3` words → `LOW`) to save tokens/quota.
  - Redacts PII and prepends rolling session context (up to 3 chunks per `session_id`, capped at 500 active sessions in RAM).
  - Calls `llama-3.1-8b-instant` (or `CFIC_LLM_MODEL`) with `temperature=0`, `max_tokens=60`, and strict JSON output.
  - Falls back to the local `rias_service_url` if no API key is configured.
- `api-gateway/app/core/config.py`: Added `groq_api_key`, `asr_api_model`, `llm_api_key`, `llm_base_url`, `llm_model`, and `llm_timeout_seconds`.
- `api-gateway/.env`: Template with `CFIC_GROQ_API_KEY` and model defaults.

## 3. Security & Quota Guarantees

- **In transit:** HTTPS/TLS 1.3 to Groq APIs.
- **Before LLM:** Sensitive numbers/OTPs/emails are replaced with placeholders (`[CODE]`, `[NUMBER]`, `[EMAIL]`).
- **In-memory only:** Rolling session history is stored in a bounded `OrderedDict` in RAM (never written to disk/DB).
- **Token/quota savings:** Audio `< 100` bytes and transcripts `< 3` words skip API calls; LLM output is capped at `60` tokens.
