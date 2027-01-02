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

You need a running GrantLayer API. To start one locally, follow steps 1–3 of the
[quickstart](https://github.com/discodone/grantlayer/blob/main/QUICKSTART.md).

```python
from grantlayer import GrantLayerClient

client = GrantLayerClient("http://localhost:8765")

# Exchange credentials for a JWT (stored automatically for subsequent calls)
# The secret is GRANTLAYER_ADMIN_TOKEN from the server's .env; this is the local default
client.authenticate("dev", "change-me-in-production")

# Create a grant
grant = client.create_grant(
    subjectId="agent-007",
    role="viewer",
    action="read",
    resource="reports",
    validFrom="2026-01-01T00:00:00Z",
    validUntil="2099-12-31T23:59:59Z",
    createdBy="admin",
    reason="Automated report access",
)
print(grant["id"])

# Retrieve and list
fetched = client.get_grant(grant["id"])
all_grants = client.list_grants()["items"]
```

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
    GrantLayerConnectionError, # network failure
)
```
