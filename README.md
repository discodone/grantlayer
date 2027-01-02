# GrantLayer

GrantLayer gives AI agents and automated systems time-boxed permissions ("grants"), checks each action against them, and records every decision in a tamper-evident audit trail.
It is for teams that need to control what their agents may do, and to prove afterwards what was allowed or denied.

It is open source, multi-tenant and in **Developer Preview** — local evaluation and controlled pilot only. It is not production SaaS.

[![PostgreSQL CI](https://github.com/Discodone/grantlayer/actions/workflows/postgres-ci.yml/badge.svg)](https://github.com/Discodone/grantlayer/actions/workflows/postgres-ci.yml)
[![Coverage](https://img.shields.io/badge/coverage-91%25%2B-brightgreen)](https://github.com/Discodone/grantlayer)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

---

## Status

| Area | Status |
|------|--------|
| Production SaaS readiness | Not claimed |
| Tenant/workspace isolation | Enforced at API level — workspace-scoped queries, cross-workspace denial |
| Public GitHub release | Available, see [CHANGELOG.md](CHANGELOG.md) for versions |
| Real customer data in examples | None; examples use synthetic/demo data only |
| Real secrets in examples | None; use placeholders or generated local values only |

Production SaaS readiness is not claimed.
Tenant/workspace isolation is enforced at the API level: every request resolves a workspace_id and tenant_id from the operator identity, queries are scoped to them on the server, and cross-workspace access is denied by default.

---

## Quickstart

```bash
git clone https://github.com/Discodone/grantlayer.git
cd grantlayer
```

### Choose your path

- **Path A:** see a verifiable record in one command. No backend, Python stdlib only.
- **Path B:** run the real API with Docker Compose, create a grant, and watch one action being allowed and another denied. Under 5 minutes: [QUICKSTART.md](QUICKSTART.md).

To call a running API from Python, use the SDK: `pip install grantlayer`, example in [sdk/README.md](sdk/README.md).

### Path A: First Verifiable Output Quickstart

```bash
python3 examples/first_verifiable_output.py --output /tmp/grantlayer_first_output.json
```

The output matches the committed deterministic reference output `examples/first_verifiable_output.json`; [docs/first_verifiable_output.md](docs/first_verifiable_output.md) explains it.

This path is local/demo only, requires no real secrets, requires no customer data, and uses no real customer data. It involves no GitHub push and no repository visibility change.

---

## API Overview

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Liveness check |
| `GET` | `/v1/grants` | List all grants |
| `POST` | `/v1/grants` | Create a grant |
| `POST` | `/v1/grants/:id/revoke` | Revoke a grant |
| `GET` | `/v1/grant-requests` | List grant requests |
| `POST` | `/v1/grant-requests` | Submit a grant request (requires `GRANTLAYER_ENABLE_OPERATOR_MODEL=true`) |
| `POST` | `/v1/grant-requests/:id/approve` | Approve a grant request |
| `POST` | `/v1/grant-requests/:id/deny` | Deny a grant request |
| `POST` | `/v1/exercise` | Exercise a grant — records the policy-checked decision as an audit event (`/v1/demo-action` is a legacy alias that 307-redirects here) |
| `GET` | `/v1/audit-events` | List audit events |
| `GET` | `/v1/grant-executions` | List grant executions (owner, grant_admin, auditor) |

Full OpenAPI spec: `docs/openapi.yaml`. Interactive Swagger UI available at `/api/docs` when the stack is running.

---

## Architecture

GrantLayer is a Python/FastAPI backend served behind an Nginx TLS reverse proxy. Storage is PostgreSQL 16 in the Docker Compose stack (the compose default) or SQLite when running bare locally with `GRANTLAYER_DATABASE_URL` unset. All grants are signed with Ed25519 and form a tamper-evident audit chain — each event records what was decided, by whom, and when. The operator model provides a request/approval workflow: subjects submit grant requests, and operators approve or deny them. JWT authentication guards all API endpoints — RS256 by default (base64-PEM keypair via `GRANTLAYER_JWT_PRIVATE_KEY`/`GRANTLAYER_JWT_PUBLIC_KEY`), with legacy HS256 when only `GRANTLAYER_JWT_SECRET` is set; tokens encode the caller's subject, tenant, role, and expiry. Docker Compose runs the API, Nginx, PostgreSQL, Redis, and OPA.

**Audit-chain scope — the un-anchored window.** The optional on-chain anchoring commits to the audit chain only as it stood when an anchor was published. Events appended after the newest anchor sit in an un-anchored window: the row-hash chain alone cannot expose a database-level rewrite of that window (truncating to an earlier prefix, re-linking the chain after an edit, or mutating a field and re-hashing in place all yield a chain that still verifies), and no on-chain commitment covers those events until the next anchor is published. Anchors are deliberately cadence-free — each is an explicit operator act, not a scheduled job — so the window has no fixed length. This is the structural trade-off of periodic anchoring, not a defect: an anchor bounds what the past can be rewritten to, it does not protect what has not yet been anchored.

---

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `GRANTLAYER_RUNTIME_MODE` | `local` (Docker Compose) / `production` (when unset) | Runtime mode. Valid values: `local`, `demo`, `test`, `staging`, `production` |
| `GRANTLAYER_JWT_SECRET` | *(unset)* | Shared secret enabling legacy HS256 JWTs; without it the default is RS256 via `GRANTLAYER_JWT_PRIVATE_KEY`/`GRANTLAYER_JWT_PUBLIC_KEY` (base64-encoded PEM) |
| `GRANTLAYER_ENABLE_OPERATOR_MODEL` | `true` | Enable the grant request / approval workflow |
| `GRANTLAYER_ENABLE_DEMO_ENDPOINTS` | `false` | Enable demo tamper endpoints (never in production) |
| `GRANTLAYER_DATABASE_URL` | bundled PostgreSQL (Docker Compose) / SQLite (when unset) | Database URL |
| `GRANTLAYER_HOST` | `0.0.0.0` (Docker Compose) / `127.0.0.1` (when unset) | Bind address |
| `GRANTLAYER_PORT` | `8765` | HTTP port |

Copy `.env.example` to `.env` — the local-evaluation defaults boot as-is. Calling the API requires JWT material: follow QUICKSTART.md step 1 (RS256 keys) or set legacy `GRANTLAYER_JWT_ALGORITHM=HS256` plus `GRANTLAYER_JWT_SECRET`. Every variable set in `.env` is forwarded into the containers.

---

## Running locally without Docker

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export GRANTLAYER_RUNTIME_MODE=local
export GRANTLAYER_JWT_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
export GRANTLAYER_ADMIN_TOKEN=change-me-in-production
python3 -m backend
```

The API runs at `http://127.0.0.1:8765`. Get a token as in [QUICKSTART.md](QUICKSTART.md) step 4, with the admin token above as `secret`. Without `GRANTLAYER_ADMIN_TOKEN`, local mode accepts any secret.

`GRANTLAYER_RUNTIME_MODE=local` selects local-evaluation mode (SQLite auto-provisioning, relaxed gates). Valid values are `local`, `demo`, `test`, `staging`, `production`; when the variable is unset the server defaults to `production`, which deliberately refuses to start without Redis, a strong admin token, and the other hardening settings listed in [DEPLOYMENT.md](DEPLOYMENT.md).

Equivalent direct invocation:

```bash
uvicorn backend.src.api.app:app --port 8765
```

---

## Tests

Use a new shell: the `GRANTLAYER_*` variables exported above make tests fail.

```bash
pip install -r requirements-dev.txt
python3 -m pytest backend/tests/ -q -n auto -m "not doc_guard and not performance"
```

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for coding guidelines, test expectations, and the DCO recommendation. Security reports go to [SECURITY.md](SECURITY.md).

No mature public contribution process is claimed yet — this is a developer preview.

---

## License

Apache License 2.0 — see [LICENSE](LICENSE).
