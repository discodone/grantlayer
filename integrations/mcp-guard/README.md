# mcp-guard

GrantLayer decides; on its own it cannot make an agent obey. `mcp_guard.py`
closes that gap for [MCP](https://modelcontextprotocol.io) servers that speak
stdio. It sits between client and server, asks GrantLayer before every
`tools/call`, and forwards the call only on a clear yes. On a no, the model gets
a normal tool error with the reason code and the server never sees the call.

One file, Python 3.11+, no dependencies.

## What it enforces

- Every `tools/call` needs its own approval. Nothing is cached, so a revoked
  grant blocks the next call.
- **Fail closed.** GrantLayer unreachable, too slow, an unclear answer, an
  expired key or a tool missing from the config: the call is not made.
- Messages that two parsers could read differently (batches, duplicate keys) are
  refused. Everything else passes through, so older and newer MCP versions work.

## What it does NOT enforce

- **An agent that reaches the tool another way is not stopped**: through a shell,
  a second MCP entry without the guard, or the service's own API. The guard must
  be the only route, and the agent must not be able to edit the client's config.
- **It decides per tool, not per argument.** Approval for `delete_file` covers
  every path the server accepts. Limit that in the server.
- It does not check tool results, nor `resources/*` and `prompts/*`.
- It does not protect its own key. Anyone who can read the key file can act as
  this subject, including an MCP server that reads files as the same user.
- "Allowed" in the audit log means the call was permitted, not that it succeeded.
  Calls blocked by the guard itself (`guard_*` codes) appear only on stderr.

## Why arguments are not sent to GrantLayer

Tool arguments hold file contents, personal data and secrets. The audit log is
append-only and can be anchored publicly, so a leaked value could not be removed.
The guard sends subject, role, action and resource, nothing else.

## Try it in 10 minutes

You need git, curl and Python 3.13. Run everything in one terminal.

**1. Start a local GrantLayer**

```bash
git clone https://github.com/discodone/grantlayer.git && cd grantlayer
python3 -m venv .venv && source .venv/bin/activate
pip install --no-deps -r requirements.lock
export GRANTLAYER_RUNTIME_MODE=local GRANTLAYER_JWT_ALGORITHM=HS256
export GRANTLAYER_JWT_SECRET=$(openssl rand -hex 32) GRANTLAYER_ADMIN_TOKEN=$(openssl rand -hex 32)
python3 -m backend > /tmp/grantlayer.log 2>&1 &
curl -sS --retry 20 --retry-connrefused --retry-delay 1 http://127.0.0.1:8765/health
```

**2. As the operator, create a key for the guard and a grant for reading**

```bash
post() { curl -sS "http://127.0.0.1:8765$1" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d "$2"; }
field() { python3 -c "import json, sys; print(json.load(sys.stdin)['$1'])"; }
TOKEN=$(post /v1/auth/token '{"operator_id": "admin", "secret": "'$GRANTLAYER_ADMIN_TOKEN'"}' | field access_token)

mkdir -p ~/.config/grantlayer
(umask 077; post /v1/api-keys '{"name": "mcp-guard", "scopes": ["read_write"], "subjectId": "notes-agent"}' | field key > ~/.config/grantlayer/mcp-guard.key)

GRANT=$(post /v1/grants '{"subjectId": "notes-agent", "role": "agent", "action": "read", "resource": "notes",
  "validFrom": "2026-01-01T00:00:00Z", "validUntil": "2030-01-01T00:00:00Z",
  "createdBy": "admin", "reason": "trying mcp-guard"}' | field id)
```

**3. Call both tools of the example server through the guard**

```bash
cd integrations/mcp-guard
call() { echo '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "'$1'"}}' |
  python3 mcp_guard.py --config example/guard.json -- python3 example/notes_server.py; }
call read_notes      # the notes
call delete_notes    # isError, no_matching_grant
```

**4. Revoke the grant, then stop GrantLayer**

```bash
post /v1/grants/$GRANT/revoke '{"reason": "done"}' > /dev/null
call read_notes      # isError, grant_revoked
kill %1; wait
call read_notes      # isError, guard_grantlayer_unreachable
```

## Use it with your own server

In your MCP client, put the guard in front of the server command. Use absolute
paths:

```json
{"mcpServers": {"notes": {"command": "python3", "args": [
  "/path/to/mcp_guard.py", "--config", "/path/to/guard.json", "--",
  "python3", "/path/to/notes_server.py"]}}}
```

[`example/guard.json`](example/guard.json) shows every setting; all are required.
`tools` maps each tool name to the `action` and `resource` of your grants. `api`
must be `https` unless it points to this machine. `timeoutSeconds` covers the
whole decision. The key file is read for each call, so a key can be replaced
without a restart; the config is read once at start.

- **Limits:** a decision costs two API requests. With default settings a
  subject gets about 50 calls per minute; after that the code is
  `rate_limit_exceeded`.
- **Use counts:** a grant with `maxUses` loses one use per approval, even if the
  client cancels the call or the decision arrives too late.

Tests, from the repository root with `backend/requirements-dev.lock` installed:
`python3 -m pytest integrations/mcp-guard/tests -q`
