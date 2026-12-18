"""Authentication and profile provisioning endpoints."""

from __future__ import annotations

import logging
import uuid
from fastapi import APIRouter, Depends, Request
from firebase_admin import auth as firebase_auth
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.firebase_auth import AuthenticatedUser, get_current_user
from app.db.database import (
    create_audit_log,
    create_ws_ticket,
    get_db_session,
    provision_user_idempotent,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"])


class RegisterProfileRequest(BaseModel):
    full_name: str = Field(default="", max_length=120)


class WsTicketResponse(BaseModel):
    ticket: str
    expires_in_seconds: int


@router.get("/me", response_model=AuthenticatedUser)
async def get_me(current_user: AuthenticatedUser = Depends(get_current_user)):
    """Return the authenticated user's profile and backend-resolved role."""
    return current_user


@router.post("/register-profile", response_model=AuthenticatedUser)
async def register_profile(
    payload: RegisterProfileRequest,
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Idempotently provision or synchronize the authenticated user's profile."""
    user, created = await provision_user_idempotent(
        session,
        firebase_uid=current_user.firebase_uid,
        email=current_user.email,
        full_name=payload.full_name or current_user.full_name,
    )
    if created:
        await create_audit_log(
            session,
            user_id=user.id,
            action="USER_REGISTERED",
            resource_type="user",
            resource_id=str(user.id),
            metadata={"firebase_uid": user.firebase_uid},
            request_id=getattr(request.state, "request_id", ""),
        )
    return AuthenticatedUser(
        id=str(user.id),
        firebase_uid=user.firebase_uid,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        status=user.account_status,
    )


@router.post("/logout")
async def logout(
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Revoke Firebase refresh tokens for the current user and record audit log."""
    try:
        firebase_auth.revoke_refresh_tokens(current_user.firebase_uid)
    except Exception as exc:
        logger.warning("Failed to revoke Firebase refresh tokens: %s", type(exc).__name__)

    await create_audit_log(
        session,
        user_id=uuid.UUID(current_user.id),
        action="USER_LOGOUT",
        resource_type="user",
        resource_id=current_user.id,
        request_id=getattr(request.state, "request_id", ""),
    )
    return {"status": "logged_out"}


@router.post("/ws-ticket", response_model=WsTicketResponse)
async def issue_ws_ticket_endpoint(
    current_user: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Issue a short-lived, single-use WebSocket connection ticket persisted in PostgreSQL."""
    ticket, ttl = await create_ws_ticket(session, uuid.UUID(current_user.id))
    return WsTicketResponse(ticket=ticket, expires_in_seconds=ttl)
