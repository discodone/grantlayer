"""Failure behaviour of the Python SDK: timeouts, error types and what is retried.

Every test talks to a scripted HTTP server on the loopback interface and counts
the requests that really arrive, for the sync and the async client alike.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import sdk.grantlayer as sdk
from sdk.grantlayer import AsyncGrantLayerClient, GrantLayerClient

DROP = "drop"  # close the connection without answering
HANG = "hang"  # accept the request and never answer

EXERCISE = {"subjectId": "agent-1", "role": "viewer", "action": "read", "resource": "doc"}


def reply(status: int, body: object = None, headers: dict | None = None) -> tuple:
    raw = body if isinstance(body, str) else json.dumps(body)
    return status, raw.encode(), {"Content-Type": "application/json", **(headers or {})}


OK_LIST = reply(200, {"items": [], "total": 0, "limit": 100, "offset": 0, "nextCursor": None})
TOKEN = reply(200, {"access_token": "jwt", "token_type": "bearer", "expires_in": 3600})
BUSY = reply(503, {"error": "busy", "errorCode": "service_unavailable", "reason": "later"})
UNAUTHORIZED = reply(401, {"error": "jwt_expired", "errorCode": "jwt_expired", "reason": "old"})
DENIED = reply(
    403,
    {
        "approved": False, "result": "denied", "reason": "No grant found",
        "reasonCode": "no_matching_grant", "executionId": "exec-1",
    },
)


class ScriptedServer:
    """Answers with the scripted replies in order and repeats the last one."""

    def __init__(self) -> None:
        self.script: list = []
        self.requests: list[dict] = []
        self._released = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "json": json.loads(raw) if raw else None,
                    }
                )
                step = outer.script.pop(0) if len(outer.script) > 1 else outer.script[0]
                if step == HANG:
                    outer._released.wait(10)
                if step in (DROP, HANG):
                    self.close_connection = True
                    return
                status, body, headers = step
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = do_PATCH = _serve

            def log_message(self, *_: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    def paths(self) -> list[str]:
        return [f"{r['method']} {r['path']}" for r in self.requests]

    def close(self) -> None:
        self._released.set()
        self._server.shutdown()
        self._server.server_close()


class Driver:
    """Runs the same call on the sync or the async client."""

    def __init__(self, kind: str, server: ScriptedServer) -> None:
        self.kind = kind
        self.server = server
        cls = GrantLayerClient if kind == "sync" else AsyncGrantLayerClient
        self.client = cls(server.url, token="t", timeout=0.5, max_retries=3)

    def login(self) -> None:
        self.server.script = [TOKEN]
        self.call("authenticate", "op", "secret")
        self.server.requests.clear()

    def call(self, method: str, *args: object, **kwargs: object) -> object:
        return self.call_on(self.client, method, *args, **kwargs)

    def call_on(self, client: object, method: str, *args: object, **kwargs: object) -> object:
        if self.kind == "sync":
            return getattr(client, method)(*args, **kwargs)

        async def run() -> object:
            async with client:  # type: ignore[attr-defined]
                return await getattr(client, method)(*args, **kwargs)

        return asyncio.run(run())


@pytest.fixture
def waits(monkeypatch):
    """Record the waits between attempts instead of sitting through them."""
    recorded: list[float] = []

    async def fake_async_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(time, "sleep", recorded.append)
    monkeypatch.setattr(asyncio, "sleep", fake_async_sleep)
    return recorded


@pytest.fixture(params=["sync", "async"])
def driver(request, waits):
    server = ScriptedServer()
    yield Driver(request.param, server)
    server.close()


# ── What is retried ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("failure", [BUSY, reply(500, {"error": "x"}), reply(429, {"error": "x"}), DROP])
def test_read_is_retried(driver, failure):
    driver.server.script = [failure, OK_LIST]
    driver.call("list_grants")
    assert len(driver.server.requests) == 2


def test_read_gives_up_after_max_retries_attempts(driver):
    driver.server.script = [BUSY]
    with pytest.raises(sdk.GrantLayerServerError):
        driver.call("list_grants")
    assert len(driver.server.requests) == 3


@pytest.mark.parametrize("failure", [BUSY, reply(429, {"error": "x"}), reply(500, {"error": "x"}), DROP, HANG, UNAUTHORIZED, DENIED])
def test_exercise_is_sent_exactly_once(driver, failure):
    driver.login()
    driver.server.script = [failure]
    with pytest.raises(sdk.GrantLayerError):
        driver.call("exercise", **EXERCISE)
    assert driver.server.paths() == ["POST /v1/exercise"]


@pytest.mark.parametrize("failure", [BUSY, reply(429, {"error": "x"}), DROP])
@pytest.mark.parametrize(
    "call",
    [
        ("create_grant",),
        ("revoke_grant", "g"),
        ("approve_grant_request", "r"),
        ("create_api_key", "k"),
        ("create_webhook", "https://example.com", ["grant.created"]),
        ("revoke_api_key", "k"),
    ],
    ids=lambda call: call[0],
)
def test_state_changing_request_is_sent_once(driver, failure, call):
    driver.server.script = [failure]
    with pytest.raises(sdk.GrantLayerError):
        driver.call(*call)
    assert len(driver.server.requests) == 1


def test_lost_answer_to_a_mutation_says_it_may_have_been_processed(driver):
    driver.server.script = [DROP]
    with pytest.raises(sdk.GrantLayerConnectionError, match="may have been processed"):
        driver.call("exercise", **EXERCISE)


def test_retry_after_is_honoured(driver, waits):
    driver.server.script = [reply(429, {"error": "x"}, {"Retry-After": "7"}), OK_LIST]
    driver.call("list_grants")
    assert waits == [7]


def test_long_retry_after_is_reported_instead_of_waited_out(driver, waits):
    driver.server.script = [reply(429, {"error": "x"}, {"Retry-After": "3600"})]
    with pytest.raises(sdk.GrantLayerRateLimitError) as caught:
        driver.call("list_grants")
    assert caught.value.retry_after == 3600
    assert waits == []


@pytest.mark.parametrize("value", ["Wed, 21 Oct 2015 07:28:00 GMT", "soon", "-5"])
def test_odd_retry_after_header_does_not_break_the_client(driver, waits, value):
    driver.server.script = [reply(429, {"error": "x"}, {"Retry-After": value}), OK_LIST]
    driver.call("list_grants")
    assert all(wait >= 0 for wait in waits)


# ── Error types ──────────────────────────────────────────────────────────────


def test_timeout_has_its_own_type(driver):
    driver.client._max_retries = 1
    driver.server.script = [HANG]
    with pytest.raises(sdk.GrantLayerTimeoutError) as caught:
        driver.call("list_grants")
    assert isinstance(caught.value, sdk.GrantLayerConnectionError)


def test_timeout_is_set_by_default():
    assert GrantLayerClient("http://x")._timeout == 10.0
    assert AsyncGrantLayerClient("http://x")._timeout == 10.0


def test_dropped_connection_is_a_connection_error(driver):
    driver.server.script = [DROP]
    with pytest.raises(sdk.GrantLayerConnectionError):
        driver.call("get_grant", "g")


@pytest.mark.parametrize("body", ["{not json", "<html>proxy login</html>"])
def test_success_without_json_is_an_error(driver, body):
    driver.server.script = [reply(200, body)]
    with pytest.raises(sdk.GrantLayerResponseError):
        driver.call("get_grant", "g")


def test_redirect_is_an_error_not_an_empty_result(driver):
    driver.server.script = [reply(301, "", {"Location": "https://elsewhere.example/"})]
    with pytest.raises(sdk.GrantLayerHTTPError) as caught:
        driver.call("get_grant", "g")
    assert caught.value.status_code == 301


@pytest.mark.parametrize("wrapped", [True, False])
def test_error_code_and_reason_are_exposed(driver, wrapped):
    """The server wraps some error bodies in {"detail": ...} and not others."""
    body = {"error": "Nope", "errorCode": "invalid_field", "reason": "role is wrong"}
    driver.server.script = [reply(400, {"detail": body} if wrapped else body)]
    with pytest.raises(sdk.GrantLayerValidationError, match="Nope") as caught:
        driver.call("create_grant")
    assert caught.value.error_code == "invalid_field"
    assert caught.value.reason == "role is wrong"


def test_denied_exercise_raises_with_the_recorded_decision(driver):
    driver.server.script = [DENIED]
    with pytest.raises(sdk.GrantLayerDeniedError) as caught:
        driver.call("exercise", **EXERCISE)
    assert caught.value.decision["executionId"] == "exec-1"
    assert caught.value.error_code == "no_matching_grant"
    assert isinstance(caught.value, sdk.GrantLayerAuthError)


def test_refused_exercise_is_not_mistaken_for_a_decision(driver):
    driver.server.script = [reply(403, {"error": "Forbidden", "errorCode": "insufficient_scope"})]
    with pytest.raises(sdk.GrantLayerAuthError) as caught:
        driver.call("exercise", **EXERCISE)
    assert not isinstance(caught.value, sdk.GrantLayerDeniedError)


# ── Token handling ───────────────────────────────────────────────────────────


def test_rejected_login_is_tried_once(driver):
    driver.login()
    driver.server.script = [UNAUTHORIZED]
    with pytest.raises(sdk.GrantLayerAuthError):
        driver.call("list_grants")
    assert driver.server.paths() == ["GET /v1/grants", "POST /v1/auth/token"]


def test_error_after_token_refresh_is_the_one_reported(driver):
    driver.login()
    driver.server.script = [UNAUTHORIZED, TOKEN, reply(404, {"error": "gone"})]
    with pytest.raises(sdk.GrantLayerNotFoundError):
        driver.call("get_grant", "g")


def test_forbidden_does_not_trigger_a_login(driver):
    driver.login()
    driver.server.script = [reply(403, {"error": "Forbidden"})]
    with pytest.raises(sdk.GrantLayerAuthError):
        driver.call("list_grants")
    assert driver.server.paths() == ["GET /v1/grants"]


def test_expired_token_is_renewed_before_the_exercise(driver):
    driver.server.script = [reply(200, {"access_token": "old", "expires_in": 1})]
    driver.call("authenticate", "op", "secret")
    driver.server.requests.clear()
    driver.server.script = [TOKEN, reply(200, {"approved": True, "result": "allowed"})]
    driver.call("exercise", **EXERCISE)
    assert driver.server.paths() == ["POST /v1/auth/token", "POST /v1/exercise"]
    assert driver.server.requests[1]["headers"]["authorization"] == "Bearer jwt"


def test_workspace_clone_can_still_refresh_its_token(driver):
    driver.login()
    clone = driver.client.with_workspace("ws-1")
    driver.server.script = [UNAUTHORIZED, TOKEN, OK_LIST]
    driver.call_on(clone, "list_grants")
    assert driver.server.paths() == ["GET /v1/grants", "POST /v1/auth/token", "GET /v1/grants"]


# ── Request shape ────────────────────────────────────────────────────────────


def test_api_key_workspace_travels_in_the_header(driver):
    driver.server.script = [reply(201, {"id": "k"})]
    driver.call("create_api_key", "ci", workspace_id="ws-1", subject_id="agent-1")
    request = driver.server.requests[0]
    assert request["headers"]["x-workspace-id"] == "ws-1"
    assert request["json"] == {"name": "ci", "scopes": ["read_write"], "subjectId": "agent-1"}


def test_empty_scope_list_is_not_widened_to_read_write(driver):
    driver.server.script = [reply(201, {"id": "k"})]
    driver.call("create_api_key", "ci", scopes=[])
    assert driver.server.requests[0]["json"]["scopes"] == []


def test_grant_cursor_is_sent_as_offset(driver):
    """/v1/grants hands out a cursor but reads only offset."""
    driver.server.script = [OK_LIST]
    driver.call("list_grants", limit=10, cursor="10")
    assert driver.server.paths() == ["GET /v1/grants?limit=10&offset=10"]


def test_unset_filters_are_not_sent(driver):
    driver.server.script = [OK_LIST]
    driver.call("list_grants", limit=None)
    assert driver.server.paths() == ["GET /v1/grants"]


def test_ids_are_escaped_in_paths(driver):
    driver.server.script = [reply(200, {"id": "x"})]
    driver.call("get_grant", "a/b?c")
    assert driver.server.paths() == ["GET /v1/grants/a%2Fb%3Fc"]


# ── Return values of the published 0.2.0 API ─────────────────────────────────


@pytest.mark.parametrize("method", ["list_grants", "list_executions", "list_webhooks"])
def test_list_methods_return_a_list_that_still_reads_like_the_page(driver, method):
    page = {"items": [{"id": "1"}], "total": 5, "limit": 1, "offset": 0, "nextCursor": "1"}
    driver.server.script = [reply(200, page)]
    result = driver.call(method)
    assert isinstance(result, list)
    assert [item["id"] for item in result] == ["1"]
    assert result[0] == {"id": "1"}
    assert result["items"] == [{"id": "1"}]
    assert result["total"] == 5
    assert result.get("nextCursor") == "1"
    assert result.get("missing", 7) == 7
    assert "total" in result
    assert dict(result) == page


def test_audit_event_model_reads_the_snake_case_answer():
    event = sdk.AuditEvent(subject_id="s", matched_grant_id="g", action="read")
    assert (event.subjectId, event.matchedGrantId) == ("s", "g")
    assert event.subject_id == "s"


# ── Sync and async stay the same ─────────────────────────────────────────────


def test_async_client_has_every_sync_method_with_the_same_parameters():
    def api(cls: type) -> dict:
        return {
            name: list(inspect.signature(member).parameters)
            for name, member in inspect.getmembers(cls, inspect.isfunction)
            if not name.startswith("_")
        }

    assert api(GrantLayerClient) == api(AsyncGrantLayerClient)
