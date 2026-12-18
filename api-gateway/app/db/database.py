"""Async PostgreSQL database engine, session management, and CRUD operations."""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings
from app.db.models import AuditLog, Report, User, WebSocketTicket

logger = logging.getLogger(__name__)

VALID_ROLES = frozenset({"user", "admin"})
VALID_STATUSES = frozenset({"active", "disabled"})

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    """Return or lazily create the async PostgreSQL engine with connection pooling."""
    global _engine, _session_factory
    if _engine is None:
        _engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout,
            pool_recycle=settings.db_pool_recycle,
            pool_pre_ping=True,
        )
        _session_factory = async_sessionmaker(
            bind=_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the async session factory."""
    if _session_factory is None:
        get_engine()
    assert _session_factory is not None
    return _session_factory


async def dispose_db() -> None:
    """Dispose of the database engine and connection pool on shutdown."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding an async PostgreSQL session with commit/rollback."""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_user_by_uid(session: AsyncSession, firebase_uid: str) -> User | None:
    """Fetch a user profile by Firebase UID."""
    result = await session.execute(select(User).where(User.firebase_uid == firebase_uid))
    return result.scalar_one_or_none()


async def provision_user_idempotent(
    session: AsyncSession,
    firebase_uid: str,
    email: str,
    full_name: str = "",
) -> tuple[User, bool]:
    """Create or return an existing user profile safely and idempotently.

    Uses PostgreSQL ON CONFLICT DO NOTHING to handle concurrent provisioning.
    Always assigns the default role 'user' on creation.
    Returns (User, created_bool).
    """
    clean_email = email.strip().lower()
    clean_name = full_name.strip()

    existing = await get_user_by_uid(session, firebase_uid)
    if existing is not None:
        return existing, False

    stmt = (
        pg_insert(User)
        .values(
            id=uuid.uuid4(),
            firebase_uid=firebase_uid,
            email=clean_email,
            full_name=clean_name,
            role="user",
            account_status="active",
        )
        .on_conflict_do_nothing()
    )
    res = await session.execute(stmt)
    await session.flush()

    user = await get_user_by_uid(session, firebase_uid)
    if user is None:
        raise RuntimeError("Failed to provision or retrieve user from PostgreSQL")
    return user, (res.rowcount or 0) > 0


async def update_user_role(
    session: AsyncSession, firebase_uid: str, new_role: str
) -> User | None:
    """Update a user's role (admin-only operation)."""
    if new_role not in VALID_ROLES:
        raise ValueError(f"Invalid role: {new_role}")
    await session.execute(
        update(User)
        .where(User.firebase_uid == firebase_uid)
        .values(role=new_role, updated_at=datetime.now(timezone.utc))
    )
    await session.flush()
    return await get_user_by_uid(session, firebase_uid)


async def list_users(
    session: AsyncSession, limit: int = 100, offset: int = 0
) -> list[User]:
    """List user profiles for admin inspection."""
    result = await session.execute(
        select(User).order_by(User.created_at.desc()).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def create_audit_log(
    session: AsyncSession,
    user_id: uuid.UUID | None,
    action: str,
    resource_type: str = "",
    resource_id: str = "",
    metadata: dict[str, Any] | None = None,
    request_id: str = "",
) -> AuditLog:
    """Record an administrative or security audit event."""
    log = AuditLog(
        id=uuid.uuid4(),
        user_id=user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        metadata_=metadata or {},
        request_id=request_id,
    )
    session.add(log)
    await session.flush()
    return log


async def list_audit_logs(
    session: AsyncSession, limit: int = 100, offset: int = 0
) -> list[AuditLog]:
    """List audit logs for admin inspection."""
    result = await session.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def create_report(
    session: AsyncSession,
    user_id: uuid.UUID,
    session_id: str = "",
    analysis_result: dict[str, Any] | None = None,
    risk_level: str = "",
) -> Report:
    """Persist an analysis report owned by a specific user."""
    report = Report(
        id=uuid.uuid4(),
        user_id=user_id,
        session_id=session_id,
        analysis_result=analysis_result or {},
        risk_level=risk_level,
    )
    session.add(report)
    await session.flush()
    return report


async def get_report_by_id(session: AsyncSession, report_id: uuid.UUID) -> Report | None:
    """Fetch a report by UUID."""
    result = await session.execute(select(Report).where(Report.id == report_id))
    return result.scalar_one_or_none()


async def list_reports_for_user(
    session: AsyncSession, user_id: uuid.UUID, limit: int = 50
) -> list[Report]:
    """List reports owned by a specific user."""
    result = await session.execute(
        select(Report)
        .where(Report.user_id == user_id)
        .order_by(Report.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


def _hash_ticket(raw_ticket: str) -> str:
    return hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()


async def create_ws_ticket(
    session: AsyncSession, user_id: uuid.UUID, ttl_seconds: int | None = None
) -> tuple[str, int]:
    """Create a short-lived, single-use WebSocket ticket, storing only its SHA-256 hash."""
    ttl = ttl_seconds if ttl_seconds is not None else settings.ws_ticket_ttl_seconds
    raw_ticket = secrets.token_urlsafe(32)
    ticket_hash = _hash_ticket(raw_ticket)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)

    ticket = WebSocketTicket(
        id=uuid.uuid4(),
        ticket_hash=ticket_hash,
        user_id=user_id,
        expires_at=expires_at,
    )
    session.add(ticket)
    await session.flush()
    return raw_ticket, ttl


async def consume_ws_ticket(session: AsyncSession, raw_ticket: str) -> uuid.UUID | None:
    """Atomically validate and consume a single-use WebSocket ticket.

    Returns user_id if valid and unconsumed, None otherwise.
    """
    now = datetime.now(timezone.utc)
    ticket_hash = _hash_ticket(raw_ticket)
    stmt = (
        update(WebSocketTicket)
        .where(
            WebSocketTicket.ticket_hash == ticket_hash,
            WebSocketTicket.consumed_at.is_(None),
            WebSocketTicket.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(WebSocketTicket.user_id)
    )
    result = await session.execute(stmt)
    row = result.first()
    return row[0] if row else None
