# Kyfab control plane

Python 3.12+ modular monolith for Kyfab. This directory is the shared platform
base owned by A; B and C add their domain modules under `src/kyfab/modules/`.

> Status: platform bootstrap (A-01/A-02), the A-03 OIDC login and session path,
> the A-04 enterprise/team/user/member governance slice, the A-05 permission
> query/guard service, the A-06 service credential slice, the A-07 quota
> policy slice, the A-08 platform common foundations, and the A-09 inbox
> notification slice. Other domain APIs are not yet in place. The final
> project license is still pending.

## Quick start

Prerequisites:

- Python 3.12+ (the repository uses `uv`)
- An existing Ubuntu 24.04 LTS VMware VM, provisioned for local PostgreSQL
  17/pgvector, Redis, and MinIO

From the repository root:

```bash
# One-time VM service setup (SSH user must be able to sudo)
make dev-vm-provision KYFAB_VM_SSH=user@<vm-ip> KYFAB_VM_SSH_KEY=/path/to/key.pem

# Keep this running in a separate terminal
make dev-vm-tunnel KYFAB_VM_SSH=user@<vm-ip> KYFAB_VM_SSH_KEY=/path/to/key.pem

# In the development terminal
make control-sync
make control-migrate
cd apps/control-plane
uv run uvicorn kyfab.api.app:create_app --factory --reload
```

Local dependencies:

```bash
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
```

The OpenAPI UI is at `http://127.0.0.1:8000/api/v1/docs` in local development.
In production, docs are disabled unless `KYFAB_DOCS_ENABLED=true`.

The VM setup runs PostgreSQL, Redis, and MinIO as native systemd services on
the VM loopback interface; local development does not use Docker. See the
[VMware development VM guide](../../deploy/vm/README.md) for provisioning details,
direct-VM access, and troubleshooting.

## Authentication (A-03)

Desktop login uses OIDC Authorization Code + PKCE in the system browser, then
returns to the desktop through a one-time deep-link ticket. The control plane
validates the provider ID token, binds the identity to an enterprise user, and
issues opaque access/refresh tokens. Passwords are never stored.

```text
POST /api/v1/auth/oidc/start
GET  /api/v1/auth/oidc/callback
POST /api/v1/auth/session/exchange
POST /api/v1/auth/session/refresh
POST /api/v1/auth/logout
GET  /api/v1/me
```

The full flow, provisioning rules, settings, and error codes are in
[desktop OIDC login and sessions](../../docs/architecture/authentication.md).
OIDC is disabled until `KYFAB_OIDC_ISSUER`, `KYFAB_OIDC_CLIENT_ID`,
`KYFAB_OIDC_CLIENT_SECRET`, the provider callback URI, and the desktop redirect
URI are configured. For a verified local provider, see the
[Keycloak M1 OIDC guide](../../deploy/vm/keycloak/README.md).

## IAM governance (A-04)

The A-04 slice adds tenant-scoped enterprise reads/updates, the enterprise user
directory with role/status management, team and team-member management, cursor
pagination, idempotent writes, and enterprise audit-event reads. See the
[IAM management design](../../docs/architecture/iam-management.md) for the
authorization matrix, idempotency semantics, and audit actions.

## Platform common foundations (A-08)

The platform package now provides the transactional outbox, append-only audit
helper, idempotency claims with expired-record cleanup, and shared cursor
pagination helpers. See the [platform common foundations](../../docs/architecture/platform-common.md)
for event lifecycle, retention, and request/error conventions.

## Commands

```bash
cd apps/control-plane

uv sync --extra dev
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
uv run alembic upgrade head --sql > /dev/null
```

The integration path with the real PostgreSQL, Redis, and MinIO services uses
the VMware development VM and an SSH tunnel. Unit and contract tests use
dependency overrides and do not require those services.

With the local stack running:

```bash
make control-integration
```

CI runs the same integration suite in its `integration` job with PostgreSQL and
Redis service containers plus the pinned MinIO release binary.

## Configuration

Settings use the `KYFAB_` environment prefix and load `.env` from the current
working directory. See [.env.example](.env.example) for local defaults.

| Variable | Purpose | Local default |
|---|---|---|
| `KYFAB_ENVIRONMENT` | `local`, `test`, `staging`, or `production` | `local` |
| `KYFAB_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` | `INFO` |
| `KYFAB_DATABASE_URL` | SQLAlchemy async PostgreSQL URL | `postgresql+asyncpg://kyfab:kyfab@localhost:5432/kyfab` |
| `KYFAB_REDIS_URL` | Redis URL | `redis://localhost:6379/0` |
| `KYFAB_S3_ENDPOINT_URL` | S3/MinIO endpoint | `http://localhost:9000` |
| `KYFAB_S3_ACCESS_KEY_ID` | S3 access key | `kyfab` |
| `KYFAB_S3_SECRET_ACCESS_KEY` | S3 secret key | local test value |
| `KYFAB_S3_BUCKET` | Bucket checked by readiness | `kyfab-local` |
| `KYFAB_DOCS_ENABLED` | Override OpenAPI docs availability | environment-based |
| `KYFAB_API_V1_PREFIX` | Documented API prefix | `/api/v1` |
| `KYFAB_DSH_BASELINE_VERSION` | Pinned DSH version reported by liveness | `v0.3.0-rc.4` |
| `KYFAB_OIDC_ISSUER` | OIDC provider issuer; empty disables login | empty |
| `KYFAB_OIDC_CLIENT_ID` | OIDC client identifier | empty |
| `KYFAB_OIDC_CLIENT_SECRET` | OIDC client secret; environment only | empty |
| `KYFAB_OIDC_REDIRECT_URI` | Backend OIDC callback URL | local callback URL |
| `KYFAB_OIDC_DESKTOP_REDIRECT_URI` | Desktop custom-scheme deep link | `kyfab://auth/callback` |
| `KYFAB_OIDC_SCOPES` | OIDC scopes requested | `openid email profile` |
| `KYFAB_OIDC_METADATA_CACHE_TTL_SECONDS` | Discovery cache TTL; `0` disables caching | `300` |
| `KYFAB_OIDC_JWKS_CACHE_TTL_SECONDS` | JWKS cache TTL; `0` disables caching | `300` |
| `KYFAB_AUTH_LOGIN_START_RATE_LIMIT` | Login-start attempts per client IP + enterprise slug | `30` |
| `KYFAB_AUTH_LOGIN_START_RATE_WINDOW_SECONDS` | Login-start rate-limit window | `60` |

Staging and production reject the default local S3 credentials and must set
their own values.

## Layout

```text
src/kyfab/
  api/            FastAPI app, error envelope, request ID, health/auth/me routes
  core/           Config, logging, IDs, PostgreSQL/Redis/S3 clients, probes
  modules/        Domain packages by owner:
    iam/          A: enterprise-scoped users, OIDC login transactions/sessions
    platform/     A: audit, outbox, idempotency, notifications, settings
    agent/        B: agents, versions, runtimes, project bindings
    runtime/      B: runs, leases, events, tool approvals
    messaging/    B: project-scoped A2A messages
    work/         C: projects, tasks, acceptances, authorizations, artifacts
    knowledge/    C: spaces, documents, revisions, search, project mounts
tests/            Unit and API/contract tests that do not need the VM services
migrations/       Alembic migrations
```

Cross-module boundaries:

- A module owns its tables and public service interfaces. Do not import another
  module's internal package or query another module's tables.
- `packages/protocol/` is the cross-module contract source. Domain schemas are
  generated from interface contracts; do not duplicate DTO shapes by hand.
- B cannot create a worker Run without a `TaskExecutionAuthorization` owned by C.
- A provides the permission, quota, audit, and outbox primitives; B/C use its
  public interfaces rather than maintaining a second role model.

## Health and error contract

- `GET /health/live` only proves the HTTP process is alive.
- `GET /health/ready` checks PostgreSQL, Redis, and the configured S3 bucket.
  It returns HTTP 200 only when every probe succeeds; otherwise HTTP 503 with
  `status: unavailable`.
- API errors use the shared envelope:

  ```json
  {
    "error": {
      "code": "validation_failed",
      "message": "Request validation failed",
      "details": {},
      "request_id": "..."
    }
  }
  ```

- `X-Request-ID` is echoed when safe, otherwise a UUIDv7 is generated and
  returned on the response.

## Related documents

- [Architecture overview](../../docs/architecture/overview.md)
- [Data model](../../docs/architecture/data-model.md)
- [Interface contracts](../../docs/architecture/interface-contracts.md)
- [Desktop OIDC login and sessions](../../docs/architecture/authentication.md)
- [IAM management design](../../docs/architecture/iam-management.md)
- [Development standards](../../docs/engineering/development-standards.md)
- [A workstream](../../docs/planning/workstreams/a-platform.md)
- [VMware development VM](../../deploy/vm/README.md)
- [Keycloak M1 OIDC provider](../../deploy/vm/keycloak/README.md)
