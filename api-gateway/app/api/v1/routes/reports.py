"""User-scoped analysis reports endpoints with resource ownership enforcement."""

from __future__ import annotations

import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.firebase_auth import AuthenticatedUser, get_current_user
from app.db.database import get_db_session, get_report_by_id, list_reports_for_user

router = APIRouter(prefix="/reports", tags=["Reports"])


def _serialize_report(r) -> dict:
    return {
        "id": str(r.id),
        "user_id": str(r.user_id),
        "session_id": r.session_id,
        "analysis_result": r.analysis_result,
        "risk_level": r.risk_level,
        "created_at": r.created_at.isoformat(),
    }


@router.get("")
async def list_my_reports(
    current_user: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """List analysis reports owned by the authenticated user."""
    reports = await list_reports_for_user(session, uuid.UUID(current_user.id))
    return {"reports": [_serialize_report(r) for r in reports]}


@router.get("/{report_id}")
async def get_report(
    report_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Retrieve a specific report, enforcing resource ownership (403 if not owner/admin)."""
    try:
        report_uuid = uuid.UUID(report_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid report ID format",
        )

    report = await get_report_by_id(session, report_uuid)
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found",
        )
    if str(report.user_id) != current_user.id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this report",
        )
    return _serialize_report(report)
