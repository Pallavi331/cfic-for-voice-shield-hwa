# Firebase Authentication & PostgreSQL RBAC Integration Guide

## 1. Architecture Overview

- **Identity Provider**: Firebase Authentication (Email/Password).
- **Backend Verification**: FastAPI API Gateway (`api-gateway`) verifies Firebase ID tokens via `firebase-admin` (`verify_id_token(..., check_revoked=True)`).
- **Primary Persistence**: PostgreSQL (`CFIC_DATABASE_URL`, SQLAlchemy 2.x async + `asyncpg` connection pool) stores:
  - `users`: `id` (UUID PK), `firebase_uid` (unique, indexed), `email` (unique, indexed), `full_name`, `role` (`user` | `admin`), `account_status` (`active` | `disabled`), `created_at`, `updated_at`.
  - `reports`: `id` (UUID PK), `user_id` (FK -> `users.id`), `session_id`, `analysis_result` (JSONB), `risk_level`, `created_at`.
  - `audit_logs`: `id` (UUID PK), `user_id` (nullable FK -> `users.id`), `action`, `resource_type`, `resource_id`, `metadata` (JSONB), `created_at`, `request_id`.
  - `websocket_tickets`: `id` (UUID PK), `ticket_hash` (SHA-256, unique), `user_id` (FK -> `users.id`), `expires_at`, `consumed_at`, `created_at`.
- **Internal Service-to-Service Auth**: Preserved via `X-API-Key` (`app/core/security.py`).

## 2. Database Setup & Migrations (Alembic)

1. Configure `CFIC_DATABASE_URL` in `.env` (see `.env.example`).
2. Run migrations from `api-gateway/`:
   ```bash
   alembic upgrade head
   ```
3. To roll back:
   ```bash
   alembic downgrade -1
   ```

## 3. Docker Compose Startup

`docker-compose.yml` includes `postgres` (`postgres:16-alpine`) with a persistent `postgres-data` volume and healthcheck. `api-gateway` waits for `postgres` to be healthy before starting:
```bash
docker compose up -d postgres api-gateway
```

## 4. API Contracts

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/api/v1/auth/me` | `GET` | Bearer ID Token | Return authenticated user profile & role |
| `/api/v1/auth/register-profile` | `POST` | Bearer ID Token | Idempotent profile provisioning (always assigns `user`) |
| `/api/v1/auth/logout` | `POST` | Bearer ID Token | Revoke Firebase refresh tokens & log audit event |
| `/api/v1/auth/ws-ticket` | `POST` | Bearer ID Token | Issue single-use short-lived WebSocket ticket |
| `/api/v1/reports` | `GET` | Bearer ID Token | List own reports |
| `/api/v1/reports/{report_id}` | `GET` | Bearer ID Token | Get report (403 if not owner/admin) |
| `/api/v1/admin/users` | `GET` | Admin | List all users |
| `/api/v1/admin/users/{firebase_uid}/role` | `PATCH` | Admin | Update user role (`user` \| `admin`) |
| `/api/v1/admin/audit-logs` | `GET` | Admin | View security & admin audit logs |

## 5. Testing

### PostgreSQL Integration Tests
```bash
pytest api-gateway/tests/integration/test_firebase_auth_rbac.py -v
```

### Firebase Auth Emulator Integration Procedure
1. Start the Firebase Auth Emulator: `firebase emulators:start --only auth`
2. Set `FIREBASE_AUTH_EMULATOR_HOST=localhost:9099` and `CFIC_FIREBASE_PROJECT_ID=demo-voiceshield`.
3. Obtain an ID token from the emulator and call `GET /api/v1/auth/me` with `Authorization: Bearer <token>`.
