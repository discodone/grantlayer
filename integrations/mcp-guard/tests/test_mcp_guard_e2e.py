"""End to end: MCP client -> mcp_guard.py -> example MCP server, decided by a
real GrantLayer process with its own SQLite database.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
GUARD = HERE.parent / "mcp_guard.py"
NOTES_SERVER = HERE.parent / "example" / "notes_server.py"


class Api:
    def __init__(self, url):
        self.url, self.token = url, None

    def post(self, path, body):
        request = urllib.request.Request(
            self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        if self.token:
            request.add_header("Authorization", "Bearer " + self.token)
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def get(self, path):
        request = urllib.request.Request(
            self.url + path, headers={"Authorization": "Bearer " + self.token}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)


@pytest.fixture
def grantlayer(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    admin_token = secrets.token_hex(16)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRANTLAYER_")}
    env.update(
        GRANTLAYER_RUNTIME_MODE="local",
        GRANTLAYER_DB=str(tmp_path / "grantlayer.db"),
        GRANTLAYER_PORT=str(port),
        GRANTLAYER_HOST="127.0.0.1",
        GRANTLAYER_ADMIN_TOKEN=admin_token,
        GRANTLAYER_JWT_ALGORITHM="HS256",
        GRANTLAYER_JWT_SECRET=secrets.token_hex(32),
    )
    log = open(tmp_path / "grantlayer.log", "w+")
    process = subprocess.Popen(
        [sys.executable, "-m", "backend"], cwd=REPO, env=env, stdout=log, stderr=log
    )
    api = Api(f"http://127.0.0.1:{port}")
    api.process = process
    try:
        for _ in range(300):
            try:
                urllib.request.urlopen(api.url + "/health", timeout=2).close()
                break
            except OSError:
                if process.poll() is not None:
                    break
                time.sleep(0.1)
        else:
            process.kill()
        if process.poll() is not None:
            log.seek(0)
            pytest.fail("GrantLayer did not start:\n" + log.read()[-3000:])
        credentials = {"operator_id": "admin", "secret": admin_token}
        api.token = api.post("/v1/auth/token", credentials)["access_token"]
        yield api
    finally:
        process.kill()
        process.wait()
        log.close()


def test_guard_enforces_decisions_of_a_real_grantlayer(grantlayer, tmp_path):
    key = {"name": "guard", "scopes": ["read_write"], "subjectId": "notes-agent"}
    (tmp_path / "key").write_text(grantlayer.post("/v1/api-keys", key)["key"])
    grant = {
        "subjectId": "notes-agent",
        "role": "agent",
        "action": "read",
        "resource": "notes",
        "validFrom": "2020-01-01T00:00:00Z",
        "validUntil": "2099-01-01T00:00:00Z",
        "createdBy": "admin",
        "reason": "end-to-end test",
    }
    grant_id = grantlayer.post("/v1/grants", grant)["id"]
    config = {
        "api": grantlayer.url,
        "keyFile": str(tmp_path / "key"),
        "subjectId": "notes-agent",
        "role": "agent",
        "timeoutSeconds": 10,
        "tools": {
            "read_notes": {"action": "read", "resource": "notes"},
            "delete_notes": {"action": "delete", "resource": "notes"},
        },
    }
    (tmp_path / "guard.json").write_text(json.dumps(config))
    guard = subprocess.Popen(
        [sys.executable, GUARD, "--config", tmp_path / "guard.json"]
        + ["--", sys.executable, NOTES_SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )

    def request(method, **params):
        request.id += 1
        message = {"jsonrpc": "2.0", "id": request.id, "method": method, "params": params}
        guard.stdin.write(json.dumps(message) + "\n")
        guard.stdin.flush()
        answer = json.loads(guard.stdout.readline())
        assert answer["id"] == request.id
        return answer["result"]

    request.id = 0

    def code(result):
        assert result["isError"] is True
        return result["_meta"]["de.grantlayer/reasonCode"]

    try:
        assert "2026-07-28" in request("server/discover")["supportedVersions"]
        assert request("initialize")["serverInfo"]["name"] == "notes"
        assert len(request("tools/list")["tools"]) == 2

        allowed = request("tools/call", name="read_notes", arguments={"secret": "s3ntinel"})
        assert "isError" not in allowed
        assert "buy milk" in allowed["content"][0]["text"]

        denied = request("tools/call", name="delete_notes")
        assert code(denied) == "no_matching_grant"
        # Denied means not executed: the note is still there.
        still_there = request("tools/call", name="read_notes")
        assert "buy milk" in still_there["content"][0]["text"]

        grantlayer.post(f"/v1/grants/{grant_id}/revoke", {"reason": "end-to-end test"})
        revoked = request("tools/call", name="read_notes")
        assert code(revoked) == "grant_revoked"

        log = json.dumps(grantlayer.get("/v1/audit-events?limit=100"))
        assert revoked["_meta"]["de.grantlayer/auditEventId"] in log
        assert "s3ntinel" not in log

        grantlayer.process.kill()
        grantlayer.process.wait()
        assert code(request("tools/call", name="read_notes")) == "guard_grantlayer_unreachable"
        assert len(request("tools/list")["tools"]) == 2
    finally:
        guard.stdin.close()
        assert guard.wait(timeout=15) == 0
