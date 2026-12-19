"""R3: device registration, family alerts and timestamped call reports.

Audio is deliberately never accepted by these endpoints. Only analysis metadata is persisted.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from firebase_admin import messaging
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.firebase_auth import AuthenticatedUser, ensure_firebase_initialized, get_current_user
from app.db.database import create_audit_log, create_report, get_db_session, list_reports_for_user

router = APIRouter(prefix="/r3", tags=["R3 Alerts and Dashboard"])
log = logging.getLogger(__name__)


class DeviceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fcm_token: str = Field(min_length=20, max_length=4096)
    device_name: str = Field(default="Android device", max_length=100)


class FamilyContactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    relationship: str = Field(default="Family", min_length=1, max_length=40)


class CallReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=128)
    analysis_result: dict[str, Any]
    risk_level: str = Field(default="unknown", max_length=32)
    # Deliberately no audio/audio_url/audio_base64 fields: Pydantic rejects unknown keys.


async def _ensure_r3_tables(db: AsyncSession) -> None:
    """Idempotent bootstrap for R3-only tables; also supplied as an Alembic SQL migration."""
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS r3_device_tokens (
          id UUID PRIMARY KEY, user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          fcm_token TEXT NOT NULL UNIQUE, device_name VARCHAR(100) NOT NULL DEFAULT 'Android device',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """))
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS r3_family_contacts (
          id UUID PRIMARY KEY, owner_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          family_email VARCHAR(320) NOT NULL, relationship VARCHAR(40) NOT NULL DEFAULT 'Family',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(owner_user_id, family_email)
        )
    """))


def _sanitize_analysis(value: Any) -> Any:
    """Drop audio payloads/locations recursively before persistence."""
    blocked = ("audio", "pcm", "waveform", "base64", "recording_url", "audio_url")
    if isinstance(value, dict):
        return {str(k): _sanitize_analysis(v) for k, v in value.items()
                if not any(token in str(k).lower() for token in blocked)}
    if isinstance(value, list):
        return [_sanitize_analysis(v) for v in value]
    return value


def _walk_cues(value: Any, path: str = "", out: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Extract cue-like objects while preserving supplied timestamps; never invent times."""
    if out is None:
        out = []
    if isinstance(value, dict):
        cue_text = value.get("cue") or value.get("label") or value.get("keyword")
        category = value.get("category") or value.get("type") or value.get("cue_type")
        if cue_text or (category and any(k in value for k in ("timestamp", "start", "time"))):
            out.append({
                "cue": str(cue_text or category)[:200],
                "category": str(category or "fraud_cue")[:80],
                "timestamp": value.get("timestamp", value.get("start", value.get("time"))),
                "evidence": str(value.get("evidence") or value.get("text") or "")[:500],
                "confidence": value.get("confidence"),
                "source": path[:120],
            })
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                _walk_cues(child, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _walk_cues(child, f"{path}[{i}]", out)
    return out


def _send_family_push(tokens: list[str], title: str, body: str) -> None:
    if not tokens:
        return
    try:
        ensure_firebase_initialized()
        # Firebase Admin supports multicast in bounded batches (500 tokens max).
        for start in range(0, len(tokens), 500):
            batch = tokens[start:start + 500]
            response = messaging.send_each_for_multicast(messaging.MulticastMessage(
                notification=messaging.Notification(title=title, body=body[:240]),
                data={"type": "voiceshield_family_alert"}, tokens=batch,
            ))
            log.info("R3 family push completed: success=%s failure=%s", response.success_count, response.failure_count)
    except Exception as exc:  # Do not fail report creation if push provider is temporarily unavailable.
        log.warning("R3 family push failed: %s", type(exc).__name__)


@router.post("/devices", status_code=status.HTTP_201_CREATED)
async def register_device(payload: DeviceRegistration, request: Request,
                          user: AuthenticatedUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db_session)):
    await _ensure_r3_tables(db)
    await db.execute(text("""
      INSERT INTO r3_device_tokens(id,user_id,fcm_token,device_name)
      VALUES(:id,:uid,:token,:name)
      ON CONFLICT(fcm_token) DO UPDATE SET user_id=EXCLUDED.user_id,
        device_name=EXCLUDED.device_name, updated_at=NOW()
    """), {"id": uuid.uuid4(), "uid": uuid.UUID(user.id), "token": payload.fcm_token, "name": payload.device_name})
    await create_audit_log(db, uuid.UUID(user.id), "R3_DEVICE_REGISTERED", "device", metadata={"device_name": payload.device_name}, request_id=getattr(request.state, "request_id", ""))
    return {"status": "registered"}


@router.post("/family", status_code=status.HTTP_201_CREATED)
async def add_family_contact(payload: FamilyContactRequest, request: Request,
                             user: AuthenticatedUser = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db_session)):
    if payload.email.lower() == user.email.lower():
        raise HTTPException(400, "You cannot add your own email as a family contact")
    await _ensure_r3_tables(db)
    await db.execute(text("""
      INSERT INTO r3_family_contacts(id,owner_user_id,family_email,relationship)
      VALUES(:id,:uid,:email,:relationship)
      ON CONFLICT(owner_user_id,family_email) DO UPDATE SET relationship=EXCLUDED.relationship
    """), {"id": uuid.uuid4(), "uid": uuid.UUID(user.id), "email": payload.email.lower(), "relationship": payload.relationship})
    await create_audit_log(db, uuid.UUID(user.id), "R3_FAMILY_CONTACT_ADDED", "family_contact", metadata={"family_email": payload.email.lower()}, request_id=getattr(request.state, "request_id", ""))
    return {"status": "saved", "message": "Family contact saved. They will receive alerts after they register a device in VoiceShield."}


@router.get("/family")
async def list_family_contacts(user: AuthenticatedUser = Depends(get_current_user), db: AsyncSession = Depends(get_db_session)):
    await _ensure_r3_tables(db)
    rows = (await db.execute(text("SELECT family_email,relationship,created_at FROM r3_family_contacts WHERE owner_user_id=:uid ORDER BY created_at DESC"), {"uid": uuid.UUID(user.id)})).mappings().all()
    return {"contacts": [{"email": r["family_email"], "relationship": r["relationship"], "created_at": r["created_at"].isoformat()} for r in rows]}


@router.post("/reports", status_code=status.HTTP_201_CREATED)
async def save_call_report(payload: CallReportRequest, request: Request,
                           user: AuthenticatedUser = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db_session)):
    # Save analysis JSON/cues only. Audio is never uploaded or persisted by this route.
    clean_analysis = _sanitize_analysis(payload.analysis_result)
    cues = _walk_cues(clean_analysis)
    safe_result = {"analysis": clean_analysis, "detected_cues": cues,
                   "audio_storage": "not_stored", "audio_consent": False}
    report = await create_report(db, uuid.UUID(user.id), payload.session_id, safe_result, payload.risk_level)
    await create_audit_log(db, uuid.UUID(user.id), "R3_CALL_REPORT_CREATED", "report", str(report.id),
                           {"cue_count": len(cues), "audio_stored": False}, getattr(request.state, "request_id", ""))

    family_rows = (await db.execute(text("""
      SELECT DISTINCT d.fcm_token FROM r3_family_contacts f
      JOIN users u ON LOWER(u.email)=LOWER(f.family_email) AND u.account_status='active'
      JOIN r3_device_tokens d ON d.user_id=u.id
      WHERE f.owner_user_id=:uid
    """), {"uid": uuid.UUID(user.id)})).all()
    tokens = [row[0] for row in family_rows]
    summary = f"VoiceShield detected {len(cues)} suspicious cue(s). Risk: {payload.risk_level}. Open the app to review the report."
    _send_family_push(tokens, "VoiceShield call alert", summary)
    return {"id": str(report.id), "session_id": report.session_id, "risk_level": report.risk_level,
            "created_at": report.created_at.isoformat(), "detected_cues": cues,
            "family_notifications_queued": len(tokens), "audio_storage": "not_stored"}


@router.get("/dashboard")
async def dashboard(user: AuthenticatedUser = Depends(get_current_user), db: AsyncSession = Depends(get_db_session)):
    reports = await list_reports_for_user(db, uuid.UUID(user.id), limit=50)
    total = len(reports)
    high = sum(1 for r in reports if str(r.risk_level).lower() in {"high", "critical"})
    cue_count = sum(len((r.analysis_result or {}).get("detected_cues", [])) for r in reports)
    return {"total_calls": total, "high_risk_calls": high, "detected_cues": cue_count,
            "reports": [{"id": str(r.id), "session_id": r.session_id, "risk_level": r.risk_level,
                         "created_at": r.created_at.isoformat(),
                         "detected_cues": (r.analysis_result or {}).get("detected_cues", [])} for r in reports]}
