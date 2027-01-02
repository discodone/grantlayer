# GrantLayer — Architecture

## Overview

GrantLayer is an async FastAPI application providing grant lifecycle management,
multi-tenant workspace isolation, and policy-driven access control.

```
HTTP Client
    │
    ▼
FastAPI ASGI (uvicorn)
    │  Rate-limit middleware (Redis sliding window)
    │  Correlation-ID middleware
    │  JWT / API-key authentication (per-route Depends)
    ▼
Router layer  (backend/src/api/routers/)
    │  Input validation (Pydantic schemas)
    │  Workspace context resolution
    │  OPA policy check (optional, fail-closed)
    ▼
Service layer (backend/src/*/service.py)
    │  Business logic — grants, grant-requests, operators, etc.
    │  Audit event emission
    ▼
Repository layer (backend/src/core/repositories*.py)
    │  SQLAlchemy async sessions
    │  ORM queries — no handwritten SQL (see exceptions below)
    ▼
Database (SQLite for dev/test · PostgreSQL 16 for production)
```

---

## Layer responsibilities

### Router (`backend/src/api/routers/`)

Each domain has its own router module (e.g., `grants.py`, `grant_requests.py`,
`webhooks.py`). Routers:

- Accept and validate HTTP requests via Pydantic schemas.
- Authenticate callers through `resolve_auth_and_workspace()` (a synchronous
  helper that validates JWTs, API keys, and admin tokens, then resolves the
  `tenant_id`/`workspace_id` from the token payload or request headers).
- Enforce write-scope on API keys (`enforce_api_key_write_scope`).
- Optionally call the OPA policy engine before mutating state.
- Delegate business logic to the service layer; never touch the DB directly.

### Service layer (`backend/src/*/service.py`)

- `AsyncGrantService` — grant CRUD, expiry, use-count enforcement.
- `AsyncGrantRequestService` — approval/denial workflow, state-machine transitions.
- `OperatorService` — operator record management.
- `WebhookService` — webhook fan-out, delivery with exponential backoff, SSRF guard.

Services own the audit trail: every mutating action emits a structured audit
event (row-hash chained for tamper evidence).

### Repository layer (`backend/src/core/repositories*.py`)

Two implementations behind a common Protocol:

| Module | Engine |
|--------|--------|
| `repositories.py` | In-memory (for unit tests) |
| `repositories_sqlalchemy.py` | SQLAlchemy `AsyncSession` |

Repositories are injected as FastAPI dependencies via factory functions
(`get_async_grant_service`, etc.).

### ORM models (`backend/src/core/orm.py`)

Twelve SQLAlchemy ORM classes: `Grant`, `GrantRequest`, `GrantExecution`,
`Operator`, `AuditEvent`, `Workspace`, `WorkspaceMember`, `ApiKey`, `Webhook`,
`WebhookDelivery`, `Challenge`, `AuditSeq`.

### Schema migrations

Alembic is authoritative for provisioning and upgrading a production database.
The revisions live in `backend/migrations_alembic/` (config `backend/alembic.ini`);
`make migrate` — equivalently `alembic upgrade head` — is the **only** supported
way to provision or upgrade a production (PostgreSQL) database.

A second, file-based migration runner exists under `backend/src/migrations/`. It
is **dev/test-only, SQLite-only, and frozen** — no new runner migrations are
added. `init_db()` runs it only when Alembic does **not** own the schema; once an
`alembic_version` table is present, `init_db()` detects it and skips the runner,
so it no longer provisions Alembic-managed databases. If the runner ever finds an
Alembic-provisioned database, it fails loud (`RuntimeError`) rather than silently
diverging.

A directional parity test — `backend/tests/test_migration_parity.py` — fails CI
if a runner migration ever adds an object Alembic lacks (Alembic is allowed to be
ahead; the frozen runner never received `anchor_records`).

---

## Auth and multi-tenancy

### Authentication

Three credential types are supported simultaneously:

| Type | Where validated | Typical callers |
|------|----------------|-----------------|
| RS256/HS256 JWT | `validate_jwt_header()` | Operators, agents |
| API key (HMAC-SHA256 prefix) | `validate_api_key()` | M2M integrations |
| Admin token | `validate_admin_token()` | Bootstrap / internal tooling |

`JWT_STRICT_CLAIMS=true` (the default) rejects tokens missing `iss` or `aud`.

### Workspace isolation

Every data-access call carries `tenant_id` and `workspace_id`. Both values
come from the authenticated token — never from user-supplied request parameters.
`resolve_auth_and_workspace()` enforces membership checks before any query runs.

---

## Policy engine (OPA)

When `GRANTLAYER_OPA_URL` is set, the `evaluate_policy` / `evaluate_policy_sync`
helpers POST to OPA's `/v1/data/grantlayer/allow` endpoint. On error (OPA
unreachable or misconfigured) the helpers **raise `HTTPException(503)`**
rather than defaulting to allow. This is the fail-closed posture.

---

## Rate limiting

A Redis-backed sliding-window rate limiter (`backend/src/api/rate_limit.py`)
applies per-IP limits. Client IP is extracted from `X-Forwarded-For` (first
hop) with a fallback to the direct TCP peer. The `plan_tier` claim in the JWT
payload selects among `free`, `pro`, and `enterprise` bucket sizes.

The `/v1/auth/token` endpoint has a tighter per-IP limit (10 req/min) to
throttle credential stuffing.

---

## Webhook delivery

Webhooks are delivered by `WebhookService._deliver_with_retry`:

1. SSRF guard — blocks private and loopback IPs using `socket.getaddrinfo` +
   `ipaddress`; unresolvable hosts are allowed (delivery fails naturally).
2. HMAC-SHA256 payload signature added as `X-GrantLayer-Signature`.
3. Up to 3 retries with exponential back-off (`asyncio.sleep`).
4. Every attempt (success or failure) is recorded in `WebhookDelivery`.

---

## Startup gate

In production-like modes (`GRANTLAYER_RUNTIME_MODE=production`), the FastAPI
lifespan context calls `config.startup_errors()` at boot. If any required
configuration is absent or invalid the process exits immediately rather than
serving 500s at request time.

The `/readiness` probe checks database connectivity with `SELECT 1` and Redis
availability; it returns `503` when either is unavailable.

---

## Database conventions

**Standard path:** SQLAlchemy ORM or `session.execute(text(…).bindparams(…))`.

**Known exceptions using raw `text()` SQL:**

| File | Reason |
|------|--------|
| `audit/audit_log.py` | Audit hash-chain insert uses parameterised `text()` to guarantee column ordering across SQLite and PostgreSQL |
| `api/routers/api_keys.py` | API-key lookup/revoke/last-used-update using `conn.execute(text(…))` through the legacy `_ConnectionWrapper` shim |
| `core/db.py` | `_ConnectionWrapper` compatibility layer that translates `?`-style placeholders to named params for both engines |

These are **parameterised queries** — no string interpolation into SQL. The
CLAUDE.md guideline "no raw SQL" means no ad-hoc string interpolation, not
that `text()` is banned.

---

## Audit-chain fold and anchoring

Each workspace's audit events are folded into one head hash that is anchored to
Cardano (metadata label `923350`). Two independent implementations compute that
fold and MUST agree byte-for-byte: the backend export
(`api/routers/audit_compliance.py`) and the standalone offline verifier
(`scripts/verify-anchor.py`, which starts
`scripts/anchor_verifier/verify_anchor.py`).

**Canonical fold rule.** Per event: drop chain-metadata keys (prefixed `_`), then
emit the remaining keys as sorted, compact, ASCII-escaped JSON. `reason_code` is
the **sole** key omitted when its value is None; every other None-valued field is
folded **as `null`**; an empty string `""` is a value, not a None, and is never
omitted. Each event hash is `SHA-256(prev_hash + canonical)`, left-folded from a
64-zero genesis seed.

**The normative definition is data, not prose.**
`backend/tests/fixtures/fold_golden_vectors.json` pins the byte-exact canonical
form and chain hash (all-None optionals, a populated `reason_code`, an empty-string
`reason_code`, a mixed chain). Both implementations are held against that one
fixture in CI (`test_fold_golden_vectors.py`); a drift in either fails.

**Verifier independence.** `verify-anchor.py` is a deliberate
standard-library-only reimplementation importing **no** GrantLayer code —
depending on nothing it verifies is the point. The golden-vector fixture (data,
not shared code) is the only thing coupling the two.

**No fold-version field.** Anchor metadata carries no fold-version field; **absent
means this fold family**. The omit-when-None rule is additive and
backward-compatible — the current fold reproduces every head anchored before
`reason_code` existed (those events fold `reason_code=None` → omitted → identical
to the pre-`reason_code` canonical) — so a version number would denote nothing and
labelling existing anchors as a distinct "guardless" version would make their
re-verification fail. A version field is introduced **only** on a genuinely
non-backward-compatible change: a field rename, a change to sort or serialisation
format, or non-additive semantics. An additive nullable column (folded as `null`,
or a new omit-when-None entry) does **not** qualify.

**Standing rule for new nullable columns.** Every new nullable column on an
anchored table requires an explicit, recorded decision — folded as `null` (the
default: do nothing) or omitted-when-None (add it to the forward-only allow-list
`_FORWARD_ONLY_WHEN_NULL` in **both** fold implementations and to the golden
vectors). Columns deliberately kept out of the fold go in `_FOLD_EXCLUDED_COLUMNS`
(`test_anchor_public_fold_parity.py`). Neither list may grow silently: the
schema-anchored parity test fails on any `audit_events` column that is neither
folded nor listed.

---

## Directory map

```
backend/
  src/
    api/
      app.py              FastAPI factory + lifespan + middleware
      deps.py             Shared FastAPI Depends helpers (auth, workspace, services)
      auth_jwt.py         JWT encode/decode, validate_jwt_header()
      rate_limit.py       Redis sliding-window rate limiter
      schemas.py          Pydantic request/response models
      routers/            One module per domain (grants, grant_requests, …)
    audit/                Audit log + hash-chain + export
    core/
      config.py           Environment-driven configuration
      db.py               DB engine factory + _ConnectionWrapper shim
      models.py           Domain dataclasses
      orm.py              SQLAlchemy ORM classes
      repositories*.py    Repository Protocol + SA implementation
    grants/               Grant service + grant-request service
    operators/            Operator service
    policy/               OPA client + compliance helpers
    webhooks/             Webhook service, schemas, repository, router
  tests/                  pytest test suite (~4500 functional tests)
docs/
  openapi.yaml            OpenAPI 3.0 specification
sdk/
  grantlayer/             Python client SDK (canonical, pip-installable package)
```
