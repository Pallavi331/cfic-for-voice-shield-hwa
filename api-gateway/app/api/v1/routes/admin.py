"""Administrator-only endpoints for user management and audit logs."""

from __future__ import annotations

import uuid
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.firebase_auth import AuthenticatedUser, require_admin
from app.db.database import (
    VALID_ROLES,
    create_audit_log,
    get_db_session,
    list_audit_logs,
    list_users,
    update_user_role,
)

router = APIRouter(prefix="/admin", tags=["Admin"])


class UpdateRoleRequest(BaseModel):
    role: str = Field(..., description="Target role: 'user' or 'admin'")


def _serialize_user(u) -> dict:
    return {
        "id": str(u.id),
        "firebase_uid": u.firebase_uid,
        "email": u.email,
        "full_name": u.full_name,
        "role": u.role,
        "account_status": u.account_status,
        "created_at": u.created_at.isoformat(),
        "updated_at": u.updated_at.isoformat(),
    }


def _serialize_audit_log(log) -> dict:
    return {
        "id": str(log.id),
        "user_id": str(log.user_id) if log.user_id else None,
        "action": log.action,
        "resource_type": log.resource_type,
        "resource_id": log.resource_id,
        "metadata": log.metadata_,
        "created_at": log.created_at.isoformat(),
        "request_id": log.request_id,
    }


@router.get("/users")
async def admin_list_users(
    limit: int = 100,
    offset: int = 0,
    _admin: AuthenticatedUser = Depends(require_admin),
    session: AsyncSession = Depends(get_db_session),
):
    """List all registered user profiles (admin only)."""
    users = await list_users(session, limit=limit, offset=offset)
    return {"users": [_serialize_user(u) for u in users]}


@router.patch("/users/{firebase_uid}/role")
async def admin_update_user_role(
    firebase_uid: str,
    payload: UpdateRoleRequest,
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    session: AsyncSession = Depends(get_db_session),
):
    """Update a user's role (admin only) and record an audit log."""
    if payload.role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid role. Must be one of: {sorted(VALID_ROLES)}",
        )
    updated = await update_user_role(session, firebase_uid, payload.role)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    await create_audit_log(
        session,
        user_id=uuid.UUID(admin.id),
        action="ROLE_UPDATED",
        resource_type="user",
        resource_id=str(updated.id),
        metadata={"target_firebase_uid": firebase_uid, "new_role": payload.role},
        request_id=getattr(request.state, "request_id", ""),
    )
    return _serialize_user(updated)


@router.get("/audit-logs")
async def admin_list_audit_logs(
    limit: int = 100,
    offset: int = 0,
    _admin: AuthenticatedUser = Depends(require_admin),
    session: AsyncSession = Depends(get_db_session),
):
    """List security and administrative audit logs (admin only)."""
    logs = await list_audit_logs(session, limit=limit, offset=offset)
    return {"audit_logs": [_serialize_audit_log(log) for log in logs]}
