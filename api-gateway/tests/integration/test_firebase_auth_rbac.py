"""Integration tests for Firebase Authentication, RBAC, and PostgreSQL persistence.

Uses a real PostgreSQL database (cfic-postgres-test) and mocked Firebase Admin SDK
token verification. Real Firebase / Emulator verification is documented separately.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from firebase_admin import auth as firebase_auth
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.db.database import (
    consume_ws_ticket,
    create_report,
    create_ws_ticket,
    dispose_db,
    get_session_factory,
    provision_user_idempotent,
    update_user_role,
)
from app.main import app

TEST_DATABASE_URL = os.environ.get(
    "CFIC_TEST_DATABASE_URL",
    "postgresql+asyncpg://cfic_user:test_password@localhost:55432/cfic_voiceshield_test",
)


@pytest.fixture(autouse=True)
async def isolated_postgres(monkeypatch):
    """Point settings.database_url to the PostgreSQL test DB and truncate tables between tests."""
    monkeypatch.setattr(settings, "database_url", TEST_DATABASE_URL)
    await dispose_db()
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            text("TRUNCATE TABLE websocket_tickets, audit_logs, reports, users CASCADE;")
        )
        await session.commit()
    yield
    await dispose_db()


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _mock_verify(monkeypatch, token_map: dict[str, dict]):
    """Mock firebase_auth.verify_id_token and ensure_firebase_initialized."""
    monkeypatch.setattr("app.core.firebase_auth.ensure_firebase_initialized", lambda: None)

    def fake_verify(id_token: str, check_revoked: bool = True):
        if id_token == "expired-token":
            raise firebase_auth.ExpiredIdTokenError("Token expired", cause=None)
        if id_token == "revoked-token":
            raise firebase_auth.RevokedIdTokenError("Token revoked")
        if id_token == "disabled-token":
            raise firebase_auth.UserDisabledError("User disabled")
        if id_token not in token_map:
            raise firebase_auth.InvalidIdTokenError("Invalid token")
        return token_map[id_token]

    monkeypatch.setattr(firebase_auth, "verify_id_token", fake_verify)
    monkeypatch.setattr(firebase_auth, "revoke_refresh_tokens", lambda uid: None)


class TestAuthentication:
    async def test_missing_authorization_header_returns_401(self, client: AsyncClient):
        resp = await client.get("/api/v1/auth/me")
        assert resp.status_code == 401

    async def test_malformed_bearer_header_returns_401(self, client: AsyncClient):
        resp = await client.get("/api/v1/auth/me", headers={"Authorization": "Basic abc123"})
        assert resp.status_code == 401

    async def test_invalid_token_returns_401(self, client: AsyncClient, monkeypatch):
        _mock_verify(monkeypatch, {})
        resp = await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer bad-token"})
        assert resp.status_code == 401

    async def test_expired_token_returns_401(self, client: AsyncClient, monkeypatch):
        _mock_verify(monkeypatch, {})
        resp = await client.get(
            "/api/v1/auth/me", headers={"Authorization": "Bearer expired-token"}
        )
        assert resp.status_code == 401

    async def test_revoked_token_returns_401(self, client: AsyncClient, monkeypatch):
        _mock_verify(monkeypatch, {})
        resp = await client.get(
            "/api/v1/auth/me", headers={"Authorization": "Bearer revoked-token"}
        )
        assert resp.status_code == 401

    async def test_disabled_user_returns_403(self, client: AsyncClient, monkeypatch):
        _mock_verify(monkeypatch, {})
        resp = await client.get(
            "/api/v1/auth/me", headers={"Authorization": "Bearer disabled-token"}
        )
        assert resp.status_code == 403

    async def test_valid_token_returns_user_profile(self, client: AsyncClient, monkeypatch):
        _mock_verify(
            monkeypatch,
            {"valid-user": {"uid": "uid-1", "email": "alice@example.com", "name": "Alice"}},
        )
        resp = await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer valid-user"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["firebase_uid"] == "uid-1"
        assert data["email"] == "alice@example.com"
        assert data["role"] == "user"


class TestRegistrationAndProvisioning:
    async def test_register_profile_assigns_default_user_role_and_ignores_admin_escalation(
        self, client: AsyncClient, monkeypatch
    ):
        _mock_verify(
            monkeypatch,
            {"user-tok": {"uid": "uid-reg", "email": "bob@example.com", "name": "Bob"}},
        )
        resp = await client.post(
            "/api/v1/auth/register-profile",
            headers={"Authorization": "Bearer user-tok"},
            json={"full_name": "Bob Smith", "role": "admin"},
        )
        assert resp.status_code == 200
        assert resp.json()["role"] == "user"

        resp2 = await client.post(
            "/api/v1/auth/register-profile",
            headers={"Authorization": "Bearer user-tok"},
            json={"full_name": "Bob Smith"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["id"] == resp.json()["id"]


class TestRBACAndOwnership:
    async def test_user_can_access_own_report_but_not_others(
        self, client: AsyncClient, monkeypatch
    ):
        _mock_verify(
            monkeypatch,
            {
                "tok-a": {"uid": "uid-a", "email": "a@example.com", "name": "User A"},
                "tok-b": {"uid": "uid-b", "email": "b@example.com", "name": "User B"},
            },
        )
        factory = get_session_factory()
        async with factory() as session:
            user_a, _ = await provision_user_idempotent(session, "uid-a", "a@example.com", "User A")
            report_a = await create_report(
                session,
                user_id=user_a.id,
                session_id="sess-1",
                analysis_result={"verdict": "GENUINE"},
                risk_level="LOW",
            )
            await session.commit()
            report_id = str(report_a.id)

        resp_own = await client.get(
            f"/api/v1/reports/{report_id}",
            headers={"Authorization": "Bearer tok-a"},
        )
        assert resp_own.status_code == 200
        assert resp_own.json()["id"] == report_id

        resp_other = await client.get(
            f"/api/v1/reports/{report_id}",
            headers={"Authorization": "Bearer tok-b"},
        )
        assert resp_other.status_code == 403

    async def test_normal_user_cannot_access_admin_endpoints(
        self, client: AsyncClient, monkeypatch
    ):
        _mock_verify(
            monkeypatch,
            {"tok-u": {"uid": "uid-u", "email": "u@example.com", "name": "Normal User"}},
        )
        resp1 = await client.get(
            "/api/v1/admin/users", headers={"Authorization": "Bearer tok-u"}
        )
        assert resp1.status_code == 403
        resp2 = await client.get(
            "/api/v1/admin/audit-logs", headers={"Authorization": "Bearer tok-u"}
        )
        assert resp2.status_code == 403

    async def test_admin_can_list_users_audit_logs_and_update_role(
        self, client: AsyncClient, monkeypatch
    ):
        _mock_verify(
            monkeypatch,
            {
                "tok-admin": {"uid": "uid-admin", "email": "admin@example.com", "name": "Admin"},
                "tok-u2": {"uid": "uid-u2", "email": "u2@example.com", "name": "User 2"},
            },
        )
        await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer tok-admin"})
        await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer tok-u2"})

        factory = get_session_factory()
        async with factory() as session:
            await update_user_role(session, "uid-admin", "admin")
            await session.commit()

        resp_users = await client.get(
            "/api/v1/admin/users", headers={"Authorization": "Bearer tok-admin"}
        )
        assert resp_users.status_code == 200
        assert len(resp_users.json()["users"]) == 2

        resp_promote = await client.patch(
            "/api/v1/admin/users/uid-u2/role",
            headers={"Authorization": "Bearer tok-admin"},
            json={"role": "admin"},
        )
        assert resp_promote.status_code == 200
        assert resp_promote.json()["role"] == "admin"

        resp_logs = await client.get(
            "/api/v1/admin/audit-logs", headers={"Authorization": "Bearer tok-admin"}
        )
        assert resp_logs.status_code == 200
        assert any(log["action"] == "ROLE_UPDATED" for log in resp_logs.json()["audit_logs"])


class TestPostgresReliabilityAndWsTickets:
    async def test_ws_ticket_single_use_and_expiration(self, client: AsyncClient, monkeypatch):
        _mock_verify(
            monkeypatch,
            {"tok-ws": {"uid": "uid-ws", "email": "ws@example.com", "name": "WS User"}},
        )
        ticket_resp = await client.post(
            "/api/v1/auth/ws-ticket", headers={"Authorization": "Bearer tok-ws"}
        )
        assert ticket_resp.status_code == 200
        raw_ticket = ticket_resp.json()["ticket"]

        factory = get_session_factory()
        async with factory() as session:
            uid = await consume_ws_ticket(session, raw_ticket)
            await session.commit()
            assert uid is not None

        async with factory() as session:
            uid_replay = await consume_ws_ticket(session, raw_ticket)
            assert uid_replay is None

        async with factory() as session:
            user, _ = await provision_user_idempotent(session, "uid-ws", "ws@example.com", "WS User")
            expired_raw, _ = await create_ws_ticket(session, user.id, ttl_seconds=-10)
            await session.commit()

        async with factory() as session:
            assert await consume_ws_ticket(session, expired_raw) is None

    async def test_concurrent_user_provisioning_is_race_safe(self):
        factory = get_session_factory()

        async def provision_once():
            async with factory() as session:
                u, _ = await provision_user_idempotent(
                    session, "uid-race", "race@example.com", "Race User"
                )
                await session.commit()
                return u.id

        ids = await asyncio.gather(*(provision_once() for _ in range(5)))
        assert len(set(ids)) == 1

    async def test_conflicting_email_with_different_uid_is_rejected(self):
        factory = get_session_factory()
        async with factory() as session:
            await provision_user_idempotent(
                session, "uid-orig", "shared@example.com", "Original"
            )
            await session.commit()

        async with factory() as session:
            with pytest.raises(RuntimeError, match="Failed to provision or retrieve user"):
                await provision_user_idempotent(
                    session, "uid-other", "shared@example.com", "Other"
                )
