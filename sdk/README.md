# GrantLayer Python SDK

Python client library for the [GrantLayer](https://github.com/discodone/grantlayer) API.

## Installation

```bash
pip install grantlayer
```

Or from source:

```bash
cd sdk && pip install -e .
```

## Quick start

```python
from grantlayer import GrantLayerClient

client = GrantLayerClient("http://localhost:8765")

# Exchange credentials for a JWT (stored automatically for subsequent calls)
client.authenticate("my-operator", "my-secret")

# Create a grant
grant = client.create_grant(
    subjectId="agent-007",
    role="viewer",
    action="read",
    resource="reports",
    validFrom="2026-01-01T00:00:00Z",
    validUntil="2026-12-31T23:59:59Z",
    createdBy="admin",
    reason="Automated report access",
)
print(grant["id"])

# Retrieve and list
fetched = client.get_grant(grant["id"])
all_grants = client.list_grants()
```

## Exercising a grant

```python
from grantlayer import GrantLayerDeniedError

# The key must be bound to a subject; it then acts as that subject.
key = client.create_api_key("agent key", subject_id="agent-007")
agent = GrantLayerClient("http://localhost:8765", token=key["key"])

try:
    decision = agent.exercise(role="viewer", action="read", resource="reports")
except GrantLayerDeniedError as denied:
    print("not allowed:", denied.error_code, denied.decision["executionId"])
```

`exercise()` returns only if the decision is "allowed". It is sent exactly once,
because an allowed exercise can use up the grant. After a timeout or a lost
connection the outcome is unknown: look it up with `list_executions()` first.

## Timeouts and retries

- `timeout` is 10 seconds unless you set it.
- Reads, the login and `delete_webhook()` are tried up to `max_retries` times
  (default 3) after a timeout, a lost connection, 429 or 5xx. A `Retry-After` of
  up to 30 seconds is waited out, a longer one is raised.
- Everything else that changes state is sent once.
- After `authenticate()` the client renews its token before it expires. If the
  server still answers 401, it logs in once and repeats the refused request,
  except for `exercise()`.

`list_grants()`, `list_executions()` and `list_webhooks()` return one page. It is a
list of the items and also gives access to the page fields: `page["total"]`,
`page["nextCursor"]`.

`AsyncGrantLayerClient` has the same methods as coroutines.

## API reference

| Method | Description |
|---|---|
| `authenticate(operator_id, secret)` | Exchange credentials for a JWT; stores it on the client |
| `create_grant(**kwargs)` | Create a new grant (201) |
| `get_grant(grant_id)` | Retrieve a grant by ID |
| `list_grants(**filters)` | List grants visible to the caller (one page, under `"items"`) |
| `create_grant_request(**kwargs)` | Submit a grant request |
| `get_audit_log(**filters)` | Return audit events |
| `verify_evidence_bundle(execution_id)` | Verify the evidence of one execution |

## Exceptions

```python
from grantlayer.exceptions import (
    GrantLayerError,         # base
    GrantLayerHTTPError,     # non-2xx response
    GrantLayerAuthError,     # 401 / 403
    GrantLayerNotFoundError, # 404
    GrantLayerValidationError, # 400 / 422
    GrantLayerDeniedError,   # exercise() was answered with "denied"
    GrantLayerRateLimitError, # 429, see .retry_after
    GrantLayerServerError,   # 5xx
    GrantLayerTimeoutError,  # no answer in time (a GrantLayerConnectionError)
    GrantLayerResponseError, # success status, but the body is not JSON
    GrantLayerConnectionError, # network failure
)
```

## Testing

```bash
cd sdk && python3 -m pytest tests/ -v
```
