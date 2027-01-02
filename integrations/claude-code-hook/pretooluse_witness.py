#!/usr/bin/env python3
"""Claude Code PreToolUse hook: record every tool call in the GrantLayer log.

Two modes:

  record-only (default)  Asks GrantLayer for a decision, notes the answer, and
                         always exits 0 with empty stdout. It has no opinion on
                         the tool call, whatever happens.
  --enforce              Exits 2, which makes Claude Code block the tool call,
                         unless GrantLayer clearly said yes. No server, no key,
                         a timeout or a broken event all block (fail-closed).
                         A yes never skips Claude Code's own permission prompt.

Only the tool NAME is sent to the server. Tool input (commands, paths, file
contents) is not sent, hashed or logged. With --log-input it is added to the
local log file, and only there.

hookctl.py writes the settings entry and the key file. Overrides, all optional:
  GRANTLAYER_HOOK_API       server URL (default: "api" in the key file,
                            then http://127.0.0.1:8765)
  GRANTLAYER_HOOK_KEY_FILE  default ~/.grantlayer/claude-code/agent.json
  GRANTLAYER_HOOK_LOG       default ~/.grantlayer/claude-code/decisions.jsonl
  GRANTLAYER_HOOK_SUBJECT   default: "subjectId" in the key file, then
                            claude-code-agent

Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

HOME_DIR = os.path.join(os.path.expanduser("~"), ".grantlayer", "claude-code")
KEY_FILE = os.environ.get("GRANTLAYER_HOOK_KEY_FILE") or os.path.join(HOME_DIR, "agent.json")
LOG_FILE = os.environ.get("GRANTLAYER_HOOK_LOG") or os.path.join(HOME_DIR, "decisions.jsonl")
DEFAULT_API = "http://127.0.0.1:8765"
DEFAULT_SUBJECT = "claude-code-agent"
ROLE = "agent"
RESOURCE = "claude-code/tool"

# One budget for the whole run: reading stdin, both requests, a server that
# answers one byte at a time. A per-socket timeout alone does not cover that.
DEADLINE_S = 3.0
MAX_TOOL_NAME = 256  # the server's limit for an action name
MAX_LOGGED_INPUT = 4000
MAX_RESPONSE = 65536


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the key to another address."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def post(
    api: str, path: str, token: str, body: dict | None, timeout: float,
    method: str = "POST", max_bytes: int = MAX_RESPONSE,
) -> tuple[int, dict]:
    """Send one JSON request. Returns (status, body); body is {} if not a JSON object."""
    handlers: list[Any] = [_NoRedirect]
    if urllib.parse.urlsplit(api).hostname in ("127.0.0.1", "localhost", "::1"):
        handlers.append(urllib.request.ProxyHandler({}))  # a local server needs no proxy
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        api.rstrip("/") + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers=headers,
    )
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
            status, raw = r.status, r.read(max_bytes)
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read(max_bytes)
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    return status, parsed if isinstance(parsed, dict) else {}


def read_event(result: dict, log_input: bool) -> str | None:
    """Read the hook event from stdin. Returns the tool name, or None if unusable."""
    try:
        # Bytes, not text: the locale must not decide how the JSON is decoded.
        event = json.loads(sys.stdin.buffer.read())
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    for field in ("session_id", "tool_use_id"):
        if isinstance(event.get(field), str):
            result[field] = event[field][:128]
    if log_input and "tool_input" in event:
        text = json.dumps(event["tool_input"])
        if len(text) > MAX_LOGGED_INPUT:
            result["input_truncated"] = text[:MAX_LOGGED_INPUT]
        else:
            result["input"] = event["tool_input"]
    name = event.get("tool_name")
    if not isinstance(name, str) or not name:
        return None
    result["tool"] = name[:MAX_TOOL_NAME]
    return name


def decide(result: dict, log_input: bool) -> None:
    """Fill result["outcome"]: approved, denied or unavailable."""
    result["outcome"] = "unavailable"
    tool = read_event(result, log_input)
    if tool is None:
        result["reason"] = "invalid_event"
        return
    if len(tool) > MAX_TOOL_NAME:
        result["reason"] = "tool_name_too_long"
        return
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            config = json.load(f)
        key = config["key"]
    except (OSError, ValueError, KeyError, TypeError):
        result["reason"] = "no_usable_key_file"
        return
    api = os.environ.get("GRANTLAYER_HOOK_API") or config.get("api") or DEFAULT_API
    subject = (
        os.environ.get("GRANTLAYER_HOOK_SUBJECT") or config.get("subjectId") or DEFAULT_SUBJECT
    )
    request = {"subjectId": subject, "action": tool, "resource": RESOURCE}

    status, body = post(api, "/v1/challenges", key, request, DEADLINE_S)
    if status == 201 and "challengeId" in body:
        status, body = post(
            api, "/v1/exercise", key,
            {**request, "role": ROLE, "challengeId": body["challengeId"]}, DEADLINE_S,
        )
        if status == 200 and body.get("approved") is True:
            result.update(outcome="approved", audit_event=body.get("auditEventId"))
            return
        # Only a decision counts as a no. Other 403s (key not bound, read-only
        # key) and "result": "failed" mean the server could not decide.
        if body.get("approved") is False and body.get("result") == "denied":
            result.update(
                outcome="denied",
                reason=str(body.get("reasonCode") or "denied"),
                audit_event=body.get("auditEventId"),
            )
            return
    result["reason"] = "rate_limited" if status == 429 else str(
        body.get("errorCode") or body.get("reasonCode") or f"http_{status}"
    )


def write_log(result: dict) -> None:
    """Append one JSON line. JSON escaping keeps a tool name from forging a line."""
    order = ("tool", "outcome", "reason", "audit_event", "session_id", "tool_use_id",
             "input", "input_truncated")
    entry = {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
    entry.update((field, result[field]) for field in order if field in result)
    line = json.dumps(entry) + "\n"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(LOG_FILE)), mode=0o700, exist_ok=True)
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())  # one write, so parallel calls do not mix
        finally:
            os.close(fd)
    except OSError as exc:
        print(f"GrantLayer hook cannot write its log: {exc}", file=sys.stderr)


def main(argv: list[str]) -> int:
    """Run once and return the exit code."""
    shared: dict = {}
    done = threading.Event()

    def work() -> None:
        try:
            decide(shared, "--log-input" in argv)
        except TimeoutError:
            shared.update(outcome="unavailable", reason="timeout")
        except urllib.error.URLError as exc:
            slow = isinstance(exc.reason, TimeoutError)
            shared.update(outcome="unavailable", reason="timeout" if slow else "server_unreachable")
        except Exception as exc:
            shared.update(outcome="unavailable", reason=type(exc).__name__)
        done.set()

    threading.Thread(target=work, daemon=True).start()
    if done.wait(DEADLINE_S):
        result = dict(shared)
    else:
        result = {**shared, "outcome": "unavailable", "reason": "timeout"}
    result.setdefault("tool", "unknown")
    write_log(result)

    if "--enforce" not in argv or result["outcome"] == "approved":
        return 0
    if result["outcome"] == "denied":
        message = f"GrantLayer said no to {result['tool']!r} ({result['reason']})."
    else:
        message = (
            f"GrantLayer could not check {result['tool']!r} ({result['reason']}). "
            "Enforce mode blocks what it cannot check."
        )
    print(message, file=sys.stderr)
    return 2


if __name__ == "__main__":
    # Fail-closed when enforcing, no effect on the tool call otherwise.
    code = 2 if "--enforce" in sys.argv[1:] else 0
    try:
        code = main(sys.argv[1:])
    except BaseException as exc:
        print(f"GrantLayer hook failed: {type(exc).__name__}", file=sys.stderr)
    finally:
        # Do not wait for a worker thread that is still stuck on the network.
        sys.stderr.flush()
        os._exit(code)
