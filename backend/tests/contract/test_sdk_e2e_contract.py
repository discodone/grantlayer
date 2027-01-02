"""End-to-end contract: Python SDK, running server and docs/openapi.yaml agree.

Runs every public method of the sync and the async client against a real local
instance (HTTP, uvicorn, temporary SQLite database) and compares every answer the
server gave with docs/openapi.yaml: undocumented paths, statuses or fields,
missing required fields and wrong types all fail.
"""

from __future__ import annotations

import asyncio
import datetime
import inspect
import re
import sys
from pathlib import Path

import pytest
import yaml

import sdk.grantlayer as sdk
import sdk.grantlayer.client as client_module
from sdk.grantlayer import AsyncGrantLayerClient, GrantLayerClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sdk_live_instance import REPO_ROOT, LocalInstance  # noqa: E402

pytestmark = pytest.mark.sqlite_only

SPEC = yaml.safe_load((REPO_ROOT / "docs" / "openapi.yaml").read_text())
_JSON_TYPES = {
    "string": str, "boolean": bool, "integer": int,
    "number": (int, float), "object": dict, "array": list,
}


# ── Comparing an answer with docs/openapi.yaml ───────────────────────────────


def _mismatches(value: object, schema: dict, where: str) -> list[str]:
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        return _mismatches(value, SPEC["components"]["schemas"][name], f"{where}<{name}>")
    if "oneOf" in schema:
        attempts = [_mismatches(value, option, where) for option in schema["oneOf"]]
        return [] if [] in attempts else min(attempts, key=len)
    if value is None:
        return [] if schema.get("nullable") else [f"{where}: null is not documented"]
    expected = _JSON_TYPES.get(schema.get("type", ""), object)
    if not isinstance(value, expected) or (isinstance(value, bool) and expected is not bool and expected is not object):
        return [f"{where}: documented as {schema['type']}, got {type(value).__name__}"]
    found = []
    if "enum" in schema and value not in schema["enum"]:
        found.append(f"{where}: {value!r} is not in the documented enum")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            found += _mismatches(item, schema["items"], f"{where}[{index}]")
    if isinstance(value, dict) and "properties" in schema:
        found += [f"{where}.{key}: required but missing" for key in schema.get("required", []) if key not in value]
        for key, item in value.items():
            if key in schema["properties"]:
                found += _mismatches(item, schema["properties"][key], f"{where}.{key}")
            elif not schema.get("additionalProperties"):
                found.append(f"{where}.{key}: not documented")
    return found


def spec_mismatches(method: str, path: str, status: int, content_type: str, body: object) -> list[str]:
    """Everything in one server answer that docs/openapi.yaml does not describe."""
    where = f"{method} {path} {status}"
    templates = [
        template
        for template in SPEC["paths"]
        if re.fullmatch(re.sub(r"\\{[^/]+?\\}", "[^/]+", re.escape(template)), path)
    ]
    # A literal path wins over one with a parameter, as in the router.
    template = min(templates, key=lambda t: t.count("{"), default=None)
    operation = SPEC["paths"].get(template, {}).get(method.lower())
    if operation is None:
        return [f"{where}: operation not documented"]
    response = operation["responses"].get(str(status))
    if response is None:
        return [f"{where}: status not documented"]
    content = response.get("content")
    if content is None:
        return [] if body in (None, "") else [f"{where}: body not documented"]
    media_type = content_type.split(";")[0]
    if media_type not in content:
        return [f"{where}: {media_type} not documented"]
    return _mismatches(body, content[media_type]["schema"], where)


# ── Driving both clients through the same scenario ───────────────────────────


class Api:
    """Calls a client method by name and remembers which ones were called."""

    def __init__(self, kind: str, base_url: str, called: set, runner: asyncio.Runner, token: str | None = None) -> None:
        self._kind, self._base_url, self._called, self._runner = kind, base_url, called, runner
        cls = GrantLayerClient if kind == "sync" else AsyncGrantLayerClient
        self.client = cls(base_url, token=token)

    def other(self, token: str | None = None) -> "Api":
        return Api(self._kind, self._base_url, self._called, self._runner, token)

    def in_workspace(self, workspace_id: str) -> "Api":
        scoped = self.other()
        scoped.client = self.client.with_workspace(workspace_id)
        self._called.add("with_workspace")
        return scoped

    def __getattr__(self, name: str):
        def call(*args: object, **kwargs: object) -> object:
            self._called.add(name)
            if self._kind == "sync":
                return getattr(self.client, name)(*args, **kwargs)

            async def run() -> object:
                async with self.client:
                    return await getattr(self.client, name)(*args, **kwargs)

            return self._runner.run(run())

        return call


@pytest.fixture(scope="module")
def instance():
    with LocalInstance() as running:
        yield running


@pytest.fixture
def answers(monkeypatch):
    """Every HTTP answer the client under test receives."""
    seen: list = []
    parse = client_module._parse_response

    def recording(response):
        seen.append(response)
        return parse(response)

    monkeypatch.setattr(client_module, "_parse_response", recording)
    return seen


# Called by deprecated methods; neither the server nor the document has them.
_NO_SUCH_OPERATION = {("POST", "/v1/grant-executions"), ("GET", "/v1/policy-requirements")}


def _in_hours(hours: int) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now + datetime.timedelta(hours=hours)).isoformat()


def _grant_fields(subject: str) -> dict:
    return {
        "subjectId": subject, "role": "viewer", "action": "read", "resource": "reports",
        "validFrom": _in_hours(-1), "validUntil": _in_hours(24), "reason": "contract test",
    }


def _model_is_complete(model: type, answer: dict) -> None:
    """The SDK model names every field of the answer."""
    assert set(answer) <= set(model.model_fields), f"{model.__name__} misses fields"
    model(**answer)


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_every_client_method_against_a_running_instance(instance, answers, kind):
    called: set[str] = set()
    with asyncio.Runner() as runner:
        root = Api(kind, instance.base_url, called, runner)
        _scenario(root, instance.admin_token, kind)

    public = {
        name for name, _ in inspect.getmembers(type(root.client), inspect.isfunction)
        if not name.startswith("_")
    }
    assert called == public, "every public method must be part of this scenario"

    disagreements = []
    for response in answers:
        if (response.request.method, response.request.url.path) in _NO_SUCH_OPERATION:
            continue
        content_type = response.headers.get("content-type", "")
        body = response.json() if "json" in content_type else response.text
        disagreements += spec_mismatches(
            response.request.method, response.request.url.path, response.status_code, content_type, body
        )
    assert sorted(set(disagreements)) == []


def _scenario(root: Api, admin_token: str, kind: str) -> None:
    assert root.health()["status"] == "ok"
    assert root.other(token=admin_token).admin_health()["service"] == "grantlayer-admin"

    # ── Operators: a requester and a second person who approves
    root.authenticate("bootstrap", admin_token)
    people = []
    for name in ("requester", "approver"):
        created = root.create_operator(f"{kind}-{name}", "owner", "demo")
        person = root.other()
        person.authenticate(created["operatorId"], created["token"])
        people.append((created["operatorId"], person))
    (requester_id, requester), (approver_id, approver) = people
    spare = root.create_operator(f"{kind}-spare", "auditor", "demo")
    assert root.revoke_operator(spare["operatorId"])["revoked"] is True
    operators = {op["operatorId"]: op for op in root.list_operators()}
    assert operators[spare["operatorId"]]["active"] is False
    _model_is_complete(sdk.Operator, operators[requester_id])

    # ── Grants
    subject = f"{kind}-agent"
    grant = requester.create_grant(createdBy=requester_id, maxUses=1, **_grant_fields(subject))
    _model_is_complete(sdk.Grant, grant)
    assert requester.get_grant(grant["id"]) == grant
    others = [requester.create_grant(createdBy=requester_id, **_grant_fields(f"{kind}-{n}")) for n in range(3)]
    seen, cursor = [], None
    while True:
        page = requester.list_grants(limit=2, cursor=cursor)
        seen += [item["id"] for item in page]
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == page["total"]
    assert {grant["id"], *(other["id"] for other in others)} <= set(seen)

    revoked = requester.revoke_grant(others[0]["id"], "no longer needed")
    assert (revoked["revoked"], revoked["revokedReason"]) == (True, "no longer needed")
    with pytest.raises(sdk.GrantLayerNotFoundError) as missing:
        requester.revoke_grant(others[0]["id"])
    assert missing.value.error_code == "grant_not_found"
    requester.bulk_update_grants([others[1]["id"], others[2]["id"]], revoke=True, reason="cleanup")
    assert requester.get_grant(others[1]["id"])["revoked"] is True

    with pytest.raises(sdk.GrantLayerValidationError) as invalid:
        requester.create_grant(createdBy=requester_id, **{**_grant_fields(subject), "validUntil": _in_hours(-2)})
    assert invalid.value.error_code == "invalid_date_range"
    with pytest.raises(sdk.GrantLayerValidationError):
        requester.create_grant(subjectId=subject)

    # ── API key, and the exercise it is for
    workspace = requester.in_workspace("default")
    key = workspace.create_api_key("agent key", expires_at=_in_hours(5), subject_id=subject)
    assert (key["workspaceId"], key["subjectId"]) == ("default", subject)
    assert key["expiresAt"] is not None
    agent = root.other(token=key["key"])
    wanted = {"role": "viewer", "action": "read", "resource": "reports"}
    decision = agent.exercise(**wanted)
    assert (decision["result"], decision["matchedGrantId"]) == ("allowed", grant["id"])
    assert requester.get_grant(grant["id"])["useCount"] == 1
    with pytest.raises(sdk.GrantLayerDeniedError) as denied:
        agent.exercise(**wanted)
    assert denied.value.decision["result"] == "denied"
    unbound = requester.create_api_key("no subject", workspace_id="default")
    with pytest.raises(sdk.GrantLayerAuthError) as refused:
        root.other(token=unbound["key"]).exercise(**wanted)
    assert refused.value.error_code == "api_key_subject_unbound"
    assert not isinstance(refused.value, sdk.GrantLayerDeniedError)

    listed = {item["id"]: item for item in requester.list_api_keys()}
    assert {key["id"], unbound["id"]} <= set(listed)
    assert requester.revoke_api_key(unbound["id"])["status"] == "revoked"
    with pytest.raises(sdk.GrantLayerAuthError) as dead_key:
        root.other(token=unbound["key"]).list_grants()
    assert dead_key.value.status_code == 401

    # ── What the exercise left behind
    executions = requester.list_executions(grantId=grant["id"])
    assert [item["result"] for item in executions].count("succeeded") == 1
    execution = requester.get_execution(decision["executionId"])
    assert execution["grantId"] == grant["id"]
    _model_is_complete(sdk.GrantExecution, execution)
    assert requester.get_evidence_bundle(execution["id"])["executionId"] == execution["id"]
    assert requester.verify_evidence_bundle(execution["id"])["executionId"] == execution["id"]
    events = requester.get_audit_log(limit=5)
    assert len(events["items"]) == 5
    _model_is_complete(sdk.AuditEvent, events["items"][0])
    older = requester.get_audit_log(limit=5, cursor=events["next_cursor"])
    assert not {e["id"] for e in events["items"]} & {e["id"] for e in older["items"]}

    # ── Grant requests
    requests = [requester.create_grant_request(**_grant_fields(subject)) for _ in range(4)]
    _model_is_complete(sdk.GrantRequest, requests[0])
    ids = [request["id"] for request in requests]
    assert requester.get_grant_request(ids[0])["status"] == "requested"
    assert approver.approve_grant_request(ids[0], "fine")["request"]["approvedBy"] == approver_id
    assert approver.deny_grant_request(ids[1], "too broad")["request"]["denialReason"] == "too broad"
    with pytest.raises(sdk.GrantLayerValidationError) as no_reason:
        approver.deny_grant_request(ids[2])
    assert no_reason.value.error_code == "missing_denial_reason"
    assert approver.bulk_approve_grant_requests([ids[2]])["count"] == 1
    assert approver.bulk_reject_grant_requests([ids[3]], "no")["count"] == 1
    approved = requester.list_grant_requests(status="approved")["items"]
    assert {ids[0], ids[2]} <= {request["id"] for request in approved}

    # ── Webhooks (registered only; nothing is delivered)
    webhook = requester.create_webhook("https://hooks.example.com/x", ["grant.created"])
    _model_is_complete(sdk.WebhookSubscription, webhook)
    assert requester.get_webhook(webhook["id"]) == webhook
    assert webhook["id"] in {item["id"] for item in requester.list_webhooks()}
    assert requester.delete_webhook(webhook["id"]) is None
    assert requester.delete_webhook(webhook["id"]) is None, "deleting twice must stay harmless"
    assert requester.get_webhook(webhook["id"])["active"] is False

    # ── Methods of 0.2.0 that never had an endpoint
    with pytest.warns(DeprecationWarning), pytest.raises(sdk.GrantLayerHTTPError) as no_create:
        requester.create_execution(grantId=grant["id"])
    assert no_create.value.status_code == 405
    with pytest.warns(DeprecationWarning), pytest.raises(sdk.GrantLayerNotFoundError):
        requester.list_policy_requirements()
