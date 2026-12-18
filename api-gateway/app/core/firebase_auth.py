"""Firebase Authentication, ID token verification, and RBAC dependencies."""

from __future__ import annotations

import json
import logging
from typing import Any

import firebase_admin
from fastapi import Depends, HTTPException, Request, status
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.database import get_db_session, get_user_by_uid, provision_user_idempotent

logger = logging.getLogger(__name__)


class AuthenticatedUser(BaseModel):
    """Verified user context resolved from Firebase ID token + PostgreSQL user store."""

    id: str
    firebase_uid: str
    email: str
    full_name: str
    role: str
    status: str


def ensure_firebase_initialized() -> firebase_admin.App:
    """Initialize Firebase Admin SDK idempotently using environment configuration."""
    try:
        return firebase_admin.get_app()
    except ValueError:
        pass

    options: dict[str, Any] = {}
    if settings.firebase_project_id:
        options["projectId"] = settings.firebase_project_id

    cred = None
    if settings.firebase_credentials_json:
        cred_info = json.loads(settings.firebase_credentials_json)
        cred = credentials.Certificate(cred_info)
    elif settings.firebase_credentials_path:
        cred = credentials.Certificate(settings.firebase_credentials_path)
    else:
        cred = credentials.ApplicationDefault()

    return firebase_admin.initialize_app(cred, options=options or None)


def _extract_bearer_token(request: Request) -> str:
    """Extract Bearer token from Authorization header, raising 401 if missing or malformed."""
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected 'Bearer <token>'",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return parts[1].strip()


def verify_firebase_token(id_token: str) -> dict[str, Any]:
    """Verify a Firebase ID token using Firebase Admin SDK."""
    ensure_firebase_initialized()
    try:
        decoded = firebase_auth.verify_id_token(
            id_token,
            check_revoked=settings.firebase_check_revoked,
        )
        return decoded
    except firebase_auth.ExpiredIdTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except firebase_auth.RevokedIdTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except firebase_auth.UserDisabledError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
        )
    except Exception as exc:
        logger.warning("Firebase ID token verification failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AuthenticatedUser:
    """FastAPI dependency that verifies Firebase Bearer token and resolves user + role from PostgreSQL."""
    token = _extract_bearer_token(request)
    decoded = verify_firebase_token(token)

    uid = decoded.get("uid") or decoded.get("sub")
    if not uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject identifier",
            headers={"WWW-Authenticate": "Bearer"},
        )

    email = decoded.get("email") or f"{uid}@firebase.local"
    full_name = decoded.get("name") or ""

    user = await get_user_by_uid(session, uid)
    if user is None:
        user, _ = await provision_user_idempotent(
            session,
            firebase_uid=uid,
            email=email,
            full_name=full_name,
        )

    if user.account_status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
        )

    return AuthenticatedUser(
        id=str(user.id),
        firebase_uid=user.firebase_uid,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        status=user.account_status,
    )


async def require_admin(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """FastAPI dependency requiring the 'admin' role."""
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required",
        )
    return current_user
