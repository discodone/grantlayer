# Remote MCP connector for Claude: design

Status: proposal, 2027-01-02, based on main at `1765f65`. No code. Code paths are under
`backend/src/`; `routers/` means `api/routers/`.

## Result

**Recommendation: build it later, not now.** There are only **two good use cases, not three**. The repository
names nobody outside the project who is waiting for it, and the sign-in Claude expects does not exist yet.

- **Before any connector:** fix the access-control findings from this review. The maintainer gets the
  details privately, as `SECURITY.md` requires.
- **If something is wanted now:** build the same tools as a **local** one-file server (stage 1), without OAuth or a
  public endpoint. It can also read an export file.
- **A remote connector built only on the verifier is not the better first step** (section 5).

## 1. Use cases

| | Who and what | Verdict |
|---|---|---|
| 1 | **An operator whose agent was blocked** asks "Why was `backup-agent` refused last night?" Today that means comparing log and grants by hand | **Good.** The answer needs several calls |
| 2 | **Whoever reviews access** asks "Which grants end this week, and which were never used?" The API can filter by neither | **Good.** It leads to revoking grants |
| 3 | **An auditor** asks "Was this log rewritten since it was anchored?" | **Weak.** Through our server, the auditor must trust the operator being audited. Running the verifier locally avoids that |

## 2. Version 1: five read-only tools, at most 50 rows per result

| Tool | Input | Output | Existing code | Scope |
|---|---|---|---|---|
| `list_grants` | `state` (active, expired, revoked), `ends_within_days`, `cursor` | ID, subject, role, action, resource, validity, signature check | `GET /v1/grants`, `routers/grants.py:125`. **Missing:** both filters | `grants:read` |
| `get_grant` | `grant_id` | The same plus limits and revocation | `GET /v1/grants/{id}`, `routers/grants.py:157` | `grants:read` |
| `list_grant_uses` | `grant_id`, `cursor` | Time, result, error code, total | `GET /v1/grants/{id}/executions`, `routers/executions.py:90` | `grants:read` |
| `list_decisions` | `since`, `subject`, `only_denied`, `cursor` | Time, subject, action, resource, decision, reason code, matched grant | `GET /v1/audit-events`, `routers/audit_events.py:30`. **Missing:** all three filters, and the reason code is stored (`core/models.py:182`) but not returned (`api/schemas.py:193-211`) | `audit:read` |
| `verify_anchor` | `tx_id` (default: latest anchor), `network` | Verdict, entries covered and not covered, block time, transaction ID, what it does not prove | No endpoint. Combines the export (`routers/audit_compliance.py:146`, `:350`) with `verify_anchor.py` from PR #75. **Missing:** a way to read stored anchors (`core/orm.py:435`) | `anchor:verify` |

`verify_anchor` runs on the server and returns only the verdict, because a log does not fit through the model. At the
fixture's size (29 entries, 28,104 bytes), Claude's limit of [about 150,000 characters per result](https://claude.com/docs/connectors/building/index)
is reached near 155 entries. The latest anchor covers 1,338. I ran the PR #75 verifier against mainnet: the fixture
matches anchor 4 and, as a longer log, anchor 1 (7 entries covered, 22 not).

## 3. Sign-in

Current specification: [MCP authorization, 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization).
Claude's documentation says it [follows the 2025-03-26, 2025-06-18 and 2025-11-25 versions](https://claude.com/docs/connectors/building/index),
so the server has to serve old and new clients. These rules apply once OAuth is used.

| Required | GrantLayer today | Missing |
|---|---|---|
| Server publishes [protected resource metadata](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) (MUST); Claude needs a `401` to start sign-in, ideally [pointing to it](https://claude.com/docs/connectors/building/authentication) | `401` is plain JSON (`api/app.py:265-272`); the metadata address returns 404 | Both |
| Authorization server with OAuth 2.1, discovery and [PKCE S256](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/security-considerations) | `POST /v1/auth/token` swaps an operator secret for a one-hour JWT (`routers/auth.py:17-31`). No login page, consent or refresh | Everything. Use an existing identity provider |
| Claude identifies itself with a [client ID metadata document](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/client-registration) | Nothing | Provider support, or a client registered by hand |
| Token issued **for this server** (MUST) | OIDC checks one audience (`auth/oidc.py:304-316`); own JWTs default to `grantlayer-api` (`core/config.py:271`) | A second audience for the connector, refused by `/v1` and the other way round |
| Scopes per operation (SHOULD) | Keys have `read_only`, `read_write`, `admin` (`routers/api_keys.py:31`); JWT and OIDC carry a role | The three scopes above, checked in every tool |

- **Operator token and own JWT: no.** The first carries the full role; the second ends after an hour without renewal.
- **API key: enough for a pilot.** Claude can send [a fixed key as a request header](https://claude.com/docs/connectors/custom/remote-mcp).
  The key is bound to one workspace (`api/deps.py:43-71`) and can be revoked. But everyone using the connector shares
  it, it also works on `/v1`, and its expiry date is optional (`routers/api_keys.py:64`).
- **OIDC: the right base for real users.** Signature, issuer, audience and tenant are already checked. Gaps:
  the provider's user ID must equal our operator ID (`auth/auth.py:210`), and a user with several workspaces must
  choose one (`auth/auth.py:332-340`). Turning OIDC on also turns our own JWTs off (`api/deps.py:161-170`).

## 4. Tenant isolation and threats

The workspace comes only from the verified token, never from a tool argument. Each tool passes tenant **and** workspace
to the query, tested with two tenants and two workspaces each.

| Threat | Defence | What remains |
|---|---|---|
| **Stolen token** | Read-only, one workspace, connector only. Pilot keys expire after 30 days at most; OAuth tokens after an hour or less | The workspace is readable until the token ends. An IP allowlist cannot tell [Anthropic's customers](https://platform.claude.com/docs/en/api/ip-addresses) apart |
| **Prompt injection through audit text** | Agents choose `action` and `resource`, up to 256 characters each (`routers/demo.py:55-56`), and refused attempts are logged. So return reason codes instead of free text, shorten and mark agent-written fields, never build links from them | **Cannot be fully prevented.** Version 1 cannot change GrantLayer, but planted text could still make Claude misuse other connectors in the chat, such as email |
| **Data leaving the workspace** | Off by default, switched on per workspace. No export tool, no free text | Subject names reach Anthropic and the chat, where our erasure endpoint (`routers/gdpr.py:152`) cannot delete them |
| **Overload** | Own limit per key: 30 calls a minute, `verify_anchor` 2 a minute with cached results | Today's limiter covers only `/v1/` (`api/app.py:152`), per IP address (`:170-173`): Claude users would share one budget. Koios allows [5,000 requests a day](https://koios.rest/tiers.html); a check uses two |

Connector reads go to the application log (key ID, tool, row count), not to the audit chain.

## 5. Smallest useful version, effort, recommendation

| Stage | Content | Changed lines (estimate) | Start when |
|---|---|---|---|
| 0 | Fix the private findings; add filters, reason code and an endpoint for stored anchors | 200 to 500 | Now; useful without a connector |
| 1 | **Smallest useful version:** local server in one file, like `mcp-guard` (PR #74), using a read-only key from a file. `verify_anchor` also accepts a file path and then needs no key | 200 to 500 | You would use it yourself every week |
| 2 | Remote pilot: the same tools at `/mcp`, off by default, one workspace, API key, own rate limit | 200 to 500 | A named person needs it on the web or phone |
| 3 | OAuth through an existing identity provider, second audience, scopes, workspace choice | over 500 | A second customer, or several users per workspace |

**Why not a connector with only the verifier?** `docs/CORE_EXTRACTION_PLAN.md` (branch `gl-auto-core-extraction-plan`)
recommends a small frozen verifier; PR #75 builds it. As a remote connector it would be safe (no login, no tenant
data) but useless: Claude [sends no files to connectors added by URL](https://claude.com/docs/connectors/building/files),
only to listed ones, and a model cannot be trusted to retype a log byte for byte.

Risks:

- **Nobody uses it**, and we still operate a public endpoint.
- **The protocol moves.** The official SDK (`mcp` 2.4.1) needs pydantic 2.12; we pin 2.10.6 (`requirements.lock:75`).

Decisions for Anton:

1. **Timing:** later (recommended), stage 1 now, or not at all. Stage 0 pays off either way.
2. **Data:** may a real workspace's subject names and resources go to Anthropic? If not, only stage 0 remains.
3. **Identity provider** (only for stage 3): which one, and may our own JWTs stop working beside it?
