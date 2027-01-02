#!/usr/bin/env python3
"""mcp-guard: ask GrantLayer before every MCP tool call.

A stdio proxy between an MCP client and an MCP server:

    mcp_guard.py --config guard.json -- <server command> [args...]

Each `tools/call` is put to GrantLayer and forwarded only on a clear yes. Any
other outcome, including every kind of failure, becomes a tool error with a
reason code. All other messages pass through. Standard library only.

GrantLayer and stderr get the tool's mapped action and resource, never its
arguments: they can hold secrets and personal data, and the audit log is
append-only, so a leaked value could not be removed again.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import ipaddress
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple, NoReturn
from urllib.parse import urlsplit

MAX_ANSWER_BYTES = 1 << 20
MAX_PARALLEL_DECISIONS = 16
KILL_AFTER_SECONDS = 1.0
CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")
PARSE_ERROR, INVALID_REQUEST, INVALID_PARAMS = -32700, -32600, -32602


class Refused(Exception):
    """A client message that cannot be judged and is therefore not forwarded."""

    def __init__(self, code: int, text: str, id: Any = None) -> None:
        super().__init__(text)
        self.code, self.id = code, id


class Decision(NamedTuple):
    allowed: bool
    code: str
    audit_event: str | None = None


# ── Configuration ──────────────────────────────────────────────────────────


class Config:
    def __init__(self, raw: Any) -> None:
        keys = {"api", "keyFile", "subjectId", "role", "timeoutSeconds", "tools"}
        if not isinstance(raw, dict) or set(raw) != keys:
            raise ValueError(f"expected exactly these keys: {', '.join(sorted(keys))}")
        for name in ("api", "keyFile", "subjectId", "role"):
            if not isinstance(raw[name], str) or not raw[name]:
                raise ValueError(f"{name} must be a non-empty string")
        url = urlsplit(raw["api"])
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("api must be an http(s) URL")
        if url.scheme == "http" and not _is_loopback(url.hostname):
            raise ValueError("api must use https unless it is on this machine")
        timeout = raw["timeoutSeconds"]
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise ValueError("timeoutSeconds must be a number above 0 and up to 60")
        if not isinstance(raw["tools"], dict):
            raise ValueError("tools must be an object")
        for tool, target in raw["tools"].items():
            if (
                not isinstance(target, dict)
                or set(target) != {"action", "resource"}
                or not all(isinstance(v, str) and v for v in target.values())
            ):
                raise ValueError(f"tool {tool!r} needs exactly an action and a resource")
        self.tls, self.host, self.port = url.scheme == "https", url.hostname, url.port
        self.base_path = url.path.rstrip("/")
        self.key_file = Path(raw["keyFile"]).expanduser()
        self.subject, self.role = raw["subjectId"], raw["role"]
        self.timeout: float = timeout
        self.tools: dict[str, dict[str, str]] = raw["tools"]


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


# ── Asking GrantLayer ──────────────────────────────────────────────────────


def ask(config: Config, action: str, resource: str) -> Decision:
    """One decision, within the time limit. Every failure is a no."""
    try:
        key = config.key_file.read_text("ascii").strip()
    except (OSError, ValueError):
        key = ""
    if not key.isprintable() or not key:
        return Decision(False, "guard_no_credentials")
    try:
        return _exercise(config, key, action, resource)
    except TimeoutError:
        return Decision(False, "guard_grantlayer_timeout")
    except OSError:
        return Decision(False, "guard_grantlayer_unreachable")
    except (http.client.HTTPException, ValueError, RecursionError, Refused):
        return Decision(False, "guard_bad_answer")


def _exercise(config: Config, key: str, action: str, resource: str) -> Decision:
    # http.client follows no redirects and ignores proxy variables, so the
    # answer comes from the configured address and nowhere else.
    deadline = time.monotonic() + config.timeout
    if config.tls:
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            config.host, config.port, context=ssl.create_default_context()
        )
    else:
        connection = http.client.HTTPConnection(config.host, config.port)

    def post(path: str, body: dict[str, str]) -> tuple[int, dict[str, Any]]:
        connection.timeout = max(deadline - time.monotonic(), 0.001)
        if connection.sock:
            connection.sock.settimeout(connection.timeout)
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        connection.request("POST", config.base_path + path, json.dumps(body), headers)
        response = connection.getresponse()
        data = response.read(MAX_ANSWER_BYTES + 1)
        if time.monotonic() > deadline:
            raise TimeoutError
        answer = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates)
        if len(data) > MAX_ANSWER_BYTES or not isinstance(answer, dict):
            raise ValueError("not an answer")
        return response.status, answer

    triple = {"subjectId": config.subject, "action": action, "resource": resource}
    try:
        status, answer = post("/v1/challenges", triple)
        challenge = answer.get("challengeId")
        if status != 201:
            return _denial(answer)
        if not isinstance(challenge, str) or not challenge:
            raise ValueError("no challenge")
        status, answer = post(
            "/v1/exercise", {**triple, "role": config.role, "challengeId": challenge}
        )
    finally:
        connection.close()
    if (
        status == 200
        and answer.get("approved") is True
        and answer.get("result") == "allowed"
        and answer.get("challengeId") == challenge  # the answer to this question
    ):
        return Decision(True, "allowed", _audit_event(answer))
    return _denial(answer)


def _denial(answer: dict[str, Any]) -> Decision:
    code = answer.get("reasonCode") or answer.get("errorCode")
    if answer.get("approved", False) is not False or not isinstance(code, str):
        return Decision(False, "guard_bad_answer")
    if not CODE_PATTERN.fullmatch(code):  # it ends up in front of a model
        return Decision(False, "guard_bad_answer")
    return Decision(False, code, _audit_event(answer))


def _audit_event(answer: dict[str, Any]) -> str | None:
    event = answer.get("auditEventId")
    return event if isinstance(event, str) and re.fullmatch(r"[\w-]{1,64}", event) else None


# ── Reading client messages ────────────────────────────────────────────────


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Refused(INVALID_REQUEST, "Duplicate key in message")
    return result


def parse(line: bytes) -> tuple[bytes, dict[str, Any]]:
    """Return the line to forward and its content, or refuse it.

    The guard and the server must read the same message. So whatever two JSON
    parsers or line readers could understand differently is refused (duplicate
    keys, keys that differ only in case, batches) or neutralised (characters
    that some line readers, but not MCP, treat as the end of a message).
    """
    try:
        text = line.decode("utf-8")
        message = json.loads(text, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError):
        raise Refused(PARSE_ERROR, "Message is not valid JSON") from None
    if not isinstance(message, dict):
        raise Refused(INVALID_REQUEST, "Message is not a single JSON object")
    _check_case(message, {"jsonrpc", "id", "method", "params"})
    if not isinstance(message.get("method", ""), str):
        raise Refused(INVALID_REQUEST, "Method is not a string")
    # In valid JSON a raw CR is whitespace; the others occur only in strings.
    for char, escape in (("\r", " "), ("\x85", "\\u0085"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(char, escape)
    return text.rstrip("\n").encode("utf-8") + b"\n", message


def _check_case(obj: dict[str, Any], names: set[str]) -> None:
    for key in obj:
        if key not in names and key.casefold() in names:
            raise Refused(INVALID_REQUEST, "Ambiguous key in message")


def tool_name(message: dict[str, Any]) -> str:
    id, params = message.get("id"), message.get("params")
    if type(id) not in (str, int):
        raise Refused(INVALID_REQUEST, "Request id is not a string or integer")
    if not isinstance(params, dict) or not isinstance(params.get("name"), str):
        raise Refused(INVALID_PARAMS, "tools/call needs a tool name", id)
    _check_case(params, {"name", "arguments"})
    name: str = params["name"]
    return name


# ── The proxy ──────────────────────────────────────────────────────────────


class Guard:
    def __init__(self, config: Config, server: subprocess.Popen[bytes]) -> None:
        self.config, self.server = config, server
        self.to_server, self.to_client = threading.Lock(), threading.Lock()
        # Calls that wait for a decision; guarded by to_server, so that a
        # cancellation either stops a call or follows it to the server.
        self.waiting: dict[str | int, object] = {}
        self.pool = ThreadPoolExecutor(MAX_PARALLEL_DECISIONS)

    def pump_client(self) -> None:
        try:
            for line in sys.stdin.buffer:
                try:
                    self.handle(line)
                except Refused as problem:
                    log(f"refused a client message: {problem}")
                    error = {"code": problem.code, "message": str(problem)}
                    self.send_client({"jsonrpc": "2.0", "id": problem.id, "error": error})
        finally:  # without a reader nothing can be checked, so the server ends too
            self.pool.shutdown(wait=True)
            with self.to_server, contextlib.suppress(OSError):
                self.server.stdin.close()  # type: ignore[union-attr]

    def pump_server(self) -> None:
        for line in self.server.stdout:  # type: ignore[union-attr]
            if not self.write_client(line):
                self.server.stdout.close()  # type: ignore[union-attr]
                return

    def handle(self, line: bytes) -> None:
        if not line.strip():
            return self.send_server(line)
        line, message = parse(line)
        method = message.get("method")
        if method == "tools/call":
            if "id" not in message:
                # No answer is possible, but a lenient server might still run it.
                return log("dropped a tools/call without id")
            tool, id, ticket = tool_name(message), message["id"], object()
            with self.to_server:
                if id in self.waiting:
                    raise Refused(INVALID_REQUEST, "Request id is already in use")
                self.waiting[id] = ticket
            self.pool.submit(self.decide, line, id, tool, ticket)
            return None
        if method == "notifications/cancelled":
            params = message.get("params")
            id = params.get("requestId") if isinstance(params, dict) else None
            with self.to_server:
                valid = isinstance(id, (str, int)) and not isinstance(id, bool)
                if valid and self.waiting.pop(id, None):  # type: ignore[arg-type]
                    return log("a call was cancelled while waiting for its decision")
        return self.send_server(line)

    def decide(self, line: bytes, id: str | int, tool: str, ticket: object) -> None:
        target = self.config.tools.get(tool)
        try:
            if target is None:
                decision = Decision(False, "guard_tool_not_mapped")
            else:
                decision = ask(self.config, target["action"], target["resource"])
        except Exception as problem:  # a bug here must not become a yes or a hang
            log(f"internal error: {type(problem).__name__}")
            decision = Decision(False, "guard_internal_error")
        with self.to_server:
            cancelled = self.waiting.get(id) is not ticket
            if not cancelled:
                del self.waiting[id]
                if decision.allowed:
                    self.write_server(line)
        verdict = "cancelled" if cancelled else "forwarded" if decision.allowed else "blocked"
        event = decision.audit_event
        log(f"tool={json.dumps(tool[:128])} {verdict} code={decision.code} audit_event={event}")
        if verdict == "blocked":
            self.send_client({"jsonrpc": "2.0", "id": id, "result": tool_error(decision)})

    def send_server(self, line: bytes) -> None:
        with self.to_server:
            self.write_server(line)

    def write_server(self, line: bytes) -> None:
        try:
            self.server.stdin.write(line)  # type: ignore[union-attr]
            self.server.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError):
            pass  # the server is gone; main() notices and ends the guard

    def send_client(self, message: dict[str, Any]) -> None:
        self.write_client(json.dumps(message).encode() + b"\n")

    def write_client(self, line: bytes) -> bool:
        with self.to_client:
            try:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                return True
            except (OSError, ValueError):
                return False


def tool_error(decision: Decision) -> dict[str, Any]:
    text = f"Blocked by GrantLayer. The tool was not called. Reason code: {decision.code}"
    meta = {"de.grantlayer/reasonCode": decision.code}
    if decision.audit_event:
        meta["de.grantlayer/auditEventId"] = decision.audit_event
    return {
        "resultType": "complete",
        "content": [{"type": "text", "text": text}],
        "isError": True,
        "_meta": meta,
    }


def log(text: str) -> None:
    try:
        sys.stderr.write(f"mcp-guard: {text}\n")  # one write, so lines stay whole
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def leave(code: int) -> NoReturn:
    # Threads may still block on stdin or on the network; do not wait for them.
    os._exit(code)


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask GrantLayer before every MCP tool call.")
    parser.add_argument("--config", required=True, type=Path, help="JSON file, see README.md")
    parser.add_argument("command", nargs="+", help="the MCP server command, after --")
    args = parser.parse_args()
    try:
        text = args.config.read_text("utf-8")
        config = Config(json.loads(text, object_pairs_hook=_no_duplicates))
    except (OSError, ValueError, Refused) as problem:
        log(f"bad configuration: {problem}")
        leave(2)
    try:
        server = subprocess.Popen(args.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    except OSError as problem:
        log(f"cannot start the MCP server: {problem}")
        leave(127)

    def stop(signum: int, frame: Any) -> None:
        server.terminate()
        timer = threading.Timer(KILL_AFTER_SECONDS, server.kill)
        timer.daemon = True
        timer.start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    guard = Guard(config, server)
    output = threading.Thread(target=guard.pump_server, daemon=True)
    output.start()
    threading.Thread(target=guard.pump_client, daemon=True).start()
    code = server.wait()
    output.join(timeout=5)  # the server's last words
    leave(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()
