# GrantLayer Quickstart

Run GrantLayer locally, give an agent a permission, and see one action allowed
and another denied. Takes under 5 minutes.

---

## Prerequisites

- Docker + Docker Compose v2.24+
- `curl`, `openssl` and `python3` (used by the commands below)
- Free ports: 80, 443, 8181 and 8765

---

## 1. Clone and configure

```bash
git clone https://github.com/discodone/grantlayer.git
cd grantlayer

cp .env.example .env
```

Generate an RS256 key pair and add it to your `.env` file:

```bash
# Generate key pair
openssl genrsa -out private.pem 2048
openssl rsa -in private.pem -pubout -out public.pem

# Base64-encode and add to .env
echo "GRANTLAYER_JWT_PRIVATE_KEY=$(base64 < private.pem | tr -d '\n')" >> .env
echo "GRANTLAYER_JWT_PUBLIC_KEY=$(base64 < public.pem | tr -d '\n')" >> .env
```

> **Required:** without these keys the stack starts, but step 4 fails with
> `jwt_not_configured`.

---

## 2. Generate TLS certs (self-signed, local dev only)

```bash
./nginx/generate-certs.sh
```

This creates `nginx/certs/tls.crt` and `nginx/certs/tls.key`.
For production, replace these with a real cert (e.g. Let's Encrypt).

---

## 3. Provision the database and start the stack

The API does **not** create the PostgreSQL schema itself. Without the Alembic
step it fails to start:

```bash
# Start PostgreSQL, then apply migrations with Alembic (the authoritative path)
docker compose up -d db
docker compose run --rm api python3 -m alembic -c backend/alembic.ini upgrade head

# Start the full stack
docker compose up -d
```

> **Without PostgreSQL:** run `docker compose -f docker-compose.dev.yml up -d`
> instead. It uses SQLite and needs no migration step. There is no Nginx, so use
> `http://localhost:8765` instead of `https://localhost` below.

Services started:
| Service | URL |
|---------|-----|
| API (via Nginx HTTPS) | https://localhost |
| API (direct, no TLS) | http://localhost:8765 |

> The stack runs in `GRANTLAYER_RUNTIME_MODE=local` (evaluation defaults) unless
> you set `production` in `.env`. The Cardano anchoring worker is optional and
> profile-gated: `docker compose --profile anchoring up -d` — create the secrets
> files described in `secrets/README.md` first. The default stack needs neither.

Check the stack is healthy (Nginx may need a few seconds after the start):

```bash
# Via Nginx (TLS)
curl -k https://localhost/health
# → {"status": "ok", ...}

# Direct API port (no TLS)
curl http://localhost:8765/health
# → {"status": "ok", ...}
```

> `-k` skips self-signed cert verification. Import `nginx/certs/tls.crt`
> into your browser or OS trust store to avoid the warning.

---

## 4. Get a JWT token

```bash
export TOKEN=$(curl -s -X POST http://localhost:8765/v1/auth/token \
  -H "Content-Type: application/json" \
  -d "{\"operator_id\": \"dev\", \"secret\": \"$(grep GRANTLAYER_ADMIN_TOKEN .env | cut -d= -f2-)\"}" \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
echo "Token acquired."
```

Response shape:

```json
{
  "access_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 3600
}
```

---

## 5. Create a Grant

```bash
curl -k -s -X POST https://localhost/v1/grants \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "subjectId": "agent-001",
    "role": "viewer",
    "action": "read",
    "resource": "reports",
    "validFrom": "2025-01-01T00:00:00Z",
    "validUntil": "2099-12-31T23:59:59Z",
    "createdBy": "dev-operator",
    "reason": "quickstart test grant",
    "maxUses": 10
  }' | python3 -m json.tool
```

The response contains the new grant with its `id` and `"signatureValid": true`.

---

## 6. Use the grant

Before acting, the agent's side asks GrantLayer for a decision. Each attempt
needs a fresh one-time challenge. This tries `read` (granted) and `delete`
(not granted):

```bash
for ACTION in read delete; do
  CHALLENGE=$(curl -k -s -X POST https://localhost/v1/challenges \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"subjectId\": \"agent-001\", \"action\": \"$ACTION\", \"resource\": \"reports\"}" \
    | python3 -c "import sys,json; print(json.load(sys.stdin)['challengeId'])")
  curl -k -s -X POST https://localhost/v1/exercise \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"subjectId\": \"agent-001\", \"role\": \"viewer\", \"action\": \"$ACTION\", \"resource\": \"reports\", \"challengeId\": \"$CHALLENGE\"}"
  echo
done
# → {"approved":true,"result":"allowed",...}
# → {"approved":false,"result":"denied","reason":"No matching grant for ...",...}
```

---

## 7. Submit a Grant Request (Operator Mode)

Instead of creating a grant directly, someone can request one and a second
person approves it. This is on by default (`GRANTLAYER_ENABLE_OPERATOR_MODEL`).

```bash
export REQUEST_ID=$(curl -k -s -X POST https://localhost/v1/grant-requests \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "subjectId": "agent-007",
    "role": "viewer",
    "action": "read",
    "resource": "reports",
    "validFrom": "2025-01-01T00:00:00Z",
    "validUntil": "2099-12-31T23:59:59Z",
    "reason": "Requested access for Q4 reporting"
  }' | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
```

**Approvals need a second operator.** An operator cannot approve their own
request — approving with the same `$TOKEN` that created it returns
`403 self_approval_forbidden` by design. Mint a token for a *different*
operator id and approve with that:

```bash
# Second operator token (note operator_id "approver", not "dev"):
export APPROVER_TOKEN=$(curl -s -X POST http://localhost:8765/v1/auth/token \
  -H "Content-Type: application/json" \
  -d "{\"operator_id\": \"approver\", \"secret\": \"$(grep GRANTLAYER_ADMIN_TOKEN .env | cut -d= -f2-)\"}" \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# Approve the request:
curl -k -s -X POST "https://localhost/v1/grant-requests/$REQUEST_ID/approve" \
  -H "Authorization: Bearer $APPROVER_TOKEN" | python3 -m json.tool
```

---

## 8. Read and verify the audit log

Every decision above is recorded. The second command recomputes the hash chain
and should report `"valid":true`:

```bash
curl -k -s "https://localhost/v1/audit-events?limit=20" \
  -H "Authorization: Bearer $TOKEN" | python3 -m json.tool

curl -k -s https://localhost/v1/audit/verify -H "Authorization: Bearer $TOKEN"
```

---

## 9. Stop the stack

```bash
docker compose down
```

Data persists in Docker volumes. To delete it as well:

```bash
docker compose down -v
```

---

## Troubleshooting

### `curl: (60) SSL certificate problem`
Use `-k` (insecure) or import `nginx/certs/tls.crt` into your system trust store:

```bash
# macOS
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain nginx/certs/tls.crt

# Linux (Debian/Ubuntu)
sudo cp nginx/certs/tls.crt /usr/local/share/ca-certificates/grantlayer-dev.crt && sudo update-ca-certificates
```

### `{"error": "jwt_required"}` / 401
Your JWT is missing or expired (they last 1 hour). Repeat step 4.

### `nginx: [emerg] cannot load certificate`
Run `./nginx/generate-certs.sh` to create the self-signed certs, then restart:

```bash
docker compose restart nginx
```

### API container won't start
Check logs:

```bash
docker compose logs api
```

Common causes:
- `The file-based migration runner does not support PostgreSQL`: the Alembic
  command from step 3 has not been run.
- `GRANTLAYER_RUNTIME_MODE=production` set without the production configuration it
  enforces (strong admin token, Redis, `GRANTLAYER_UNSUBSCRIBE_SECRET`,
  `GRANTLAYER_AUDIT_HMAC_KEY`, challenge
  enforcement) — the startup gate lists each missing item in `docker compose logs api`.
  See the hardening checklist in DEPLOYMENT.md, or stay on the `local` default for evaluation.
  Valid mode values: `local`, `demo`, `test`, `staging`, `production`.

### Port already in use
Change the port mapping in `docker-compose.yml`, for example for Nginx:

```yaml
ports:
  - "8080:80"
  - "8443:443"
```

Then use `curl -k https://localhost:8443/health`.

### Upgrading from an older version

If the API stops with `RuntimeError: missing column` or `OperationalError`, the
database schema is older than the code. Rebuild the image and apply the new
migrations:

```bash
docker compose build
docker compose run --rm api python3 -m alembic -c backend/alembic.ini upgrade head
docker compose up -d
```

To start over with an empty database instead, run `docker compose down -v`
(**this deletes all grants and audit events**) and repeat step 3.

---

## JWT Authentication — Notes

GrantLayer uses **RS256 JWTs** by default (asymmetric key pair). Each token encodes:

| Claim | Value |
|-------|-------|
| `sub` | caller identifier |
| `tenant_id` | tenant namespace |
| `role` | operator role |
| `iat` | issued-at (Unix timestamp) |
| `exp` | expiry (default: 1 hour) |

Set `GRANTLAYER_JWT_PRIVATE_KEY` (base64-encoded PEM) for signing and
`GRANTLAYER_JWT_PUBLIC_KEY` (base64-encoded PEM) for verification. See Step 1
for key generation commands.

### JWT issuer and audience

Tokens without `iss` or `aud` claims are rejected (`JWT_STRICT_CLAIMS` is `true`
by default). The defaults work for this quickstart. For any real deployment set
your own values in `.env`:

```env
# Unique per deployment — prevents cross-instance token replay
GRANTLAYER_JWT_ISSUER=my-org-grantlayer-prod
GRANTLAYER_JWT_AUDIENCE=grantlayer-api-prod
```

Tokens signed by your stack will embed these values automatically. Tokens
from external issuers (OIDC) must include matching claims.

> **Do not** leave `GRANTLAYER_JWT_ISSUER` at its default `grantlayer` value
> in production. Two deployments sharing the same issuer string and signing key
> will cross-accept each other's tokens.

**For production**, also consider:
- Shorter TTLs (15–30 min) with refresh tokens
- A dedicated identity provider (Auth0, Okta, Keycloak)

**Legacy HS256:** Set `GRANTLAYER_JWT_ALGORITHM=HS256` and `GRANTLAYER_JWT_SECRET`
to use symmetric signatures. Not recommended for production.

---

## Next steps

- API reference: Swagger UI at <https://localhost/api/docs> while the stack is running
- [sdk/README.md](sdk/README.md) — call the API from Python (`pip install grantlayer`)
- [CONTRIBUTING.md](CONTRIBUTING.md) — how to run tests and contribute
- [SECURITY.md](SECURITY.md) — security policy and responsible disclosure
