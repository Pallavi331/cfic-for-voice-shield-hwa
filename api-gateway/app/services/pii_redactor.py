"""Lightweight in-memory PII redactor applied before external LLM calls."""

import re

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CARD_OR_ACCOUNT_RE = re.compile(r"\b(?:\d[ -]*?){10,19}\b")
_OTP_RE = re.compile(r"\b\d{4,8}\b")


def redact_pii(text: str) -> str:
    """Mask emails, phone/card/account numbers, and OTPs before sending text to an LLM."""
    if not text:
        return text
    redacted = _EMAIL_RE.sub("[EMAIL]", text)
    redacted = _CARD_OR_ACCOUNT_RE.sub("[NUMBER]", redacted)
    redacted = _OTP_RE.sub("[CODE]", redacted)
    return redacted
