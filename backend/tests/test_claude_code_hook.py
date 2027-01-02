"""The Claude Code hook in integrations/claude-code-hook.

The hook runs as Claude Code runs it: a separate process with JSON on stdin,
judged by exit code, stdout and its log file. Most tests use a stub server. The
last class walks through the README against a real GrantLayer server on SQLite.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HOOK_DIR = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-hook"
HOOK = HOOK_DIR / "pretooluse_witness.py"
HOOKCTL = HOOK_DIR / "hookctl.py"
SECRET = "hunter2-do-not-log"

# The shape documented at https://code.claude.com/docs/en/hooks
EVENT = {
    "session_id": "abc123",
    "prompt_id": "550e8400-e29b-41d4-a716-446655440000",
    "transcript_path": "/home/user/.claude/projects/x/transcript.jsonl",
    "cwd": "/home/user/my-project",
    "permission_mode": "default",
    "hook_event_name": "PreToolUse",
    "tool_name": "Bash",
    "tool_input": {"command": f"export TOKEN={SECRET}", "description": "Grüße 日本"},
    "tool_use_id": "toolu_01ABC123",
}

APPROVED = (200, {"approved": True, "result": "allowed", "auditEventId": "evt-1"})
DENIED = (403, {
    "approved": False, "result": "denied", "reasonCode": "no_matching_grant",
    "auditEventId": "evt-2",
})


class StubServer(ThreadingHTTPServer):
    """Answers /v1/challenges and /v1/exercise with what the test sets."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), StubHandler)
        self.challenge: tuple[int, dict] = (201, {"challengeId": "ch-1"})
        self.exercise: tuple[int, dict] = APPROVED
        self.drip = False
        self.redirect_to = ""
        self.pages: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.api = f"http://127.0.0.1:{self.server_address[1]}"


class StubHandler(BaseHTTPRequestHandler):
    server: StubServer

    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        self.server.requests.append((self.path, self.headers.get("Authorization", ""), {}))
        if self.path not in self.server.pages:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(self.server.pages[self.path]).encode())

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers["Authorization"], body))
        if self.server.redirect_to:
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
            self.end_headers()
            return
        is_challenge = self.path == "/v1/challenges"
        status, answer = self.server.challenge if is_challenge else self.server.exercise
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not self.server.drip:
            self.wfile.write(data)
            return
        # One byte at a time: every single read is fast, the whole is not.
        try:
            for byte in data:
                self.wfile.write(bytes([byte]))
                time.sleep(0.5)
        except OSError:
            pass


@pytest.fixture
def stub():
    server = StubServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


class Runner:
    def __init__(self, tmp_path: Path, api: str) -> None:
        self.log_file = tmp_path / "new-folder" / "decisions.jsonl"
        self.key_file = tmp_path / "agent.json"
        self.key_file.write_text(json.dumps({"api": api, "key": "gl_live_test"}))
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("GRANTLAYER_") and k.lower() not in ("http_proxy", "no_proxy")
        }
        self.env |= {
            "HOME": str(tmp_path),
            "GRANTLAYER_HOOK_KEY_FILE": str(self.key_file),
            "GRANTLAYER_HOOK_LOG": str(self.log_file),
        }

    def __call__(
        self, *flags: str, event: object = EVENT, raw: bytes | None = None, **env: str,
    ) -> subprocess.CompletedProcess[bytes]:
        data = json.dumps(event, ensure_ascii=False).encode() if raw is None else raw
        return subprocess.run(
            [sys.executable, str(HOOK), *flags], input=data, capture_output=True,
            env={**self.env, **env}, timeout=30,
        )

    @property
    def log(self) -> list[dict]:
        return [json.loads(line) for line in self.log_file.read_text().splitlines()]


@pytest.fixture
def run(tmp_path, stub):
    return Runner(tmp_path, stub.api)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestRecordOnly:
    def test_normal_call_is_recorded(self, run, stub):
        done = run()
        assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
        (entry,) = run.log
        assert entry.pop("time")
        assert entry == {
            "tool": "Bash", "outcome": "approved", "audit_event": "evt-1",
            "session_id": "abc123", "tool_use_id": "toolu_01ABC123",
        }
        assert [path for path, _, _ in stub.requests] == ["/v1/challenges", "/v1/exercise"]
        assert stub.requests[1][2] == {
            "subjectId": "claude-code-agent", "action": "Bash", "resource": "claude-code/tool",
            "role": "agent", "challengeId": "ch-1",
        }

    def test_tool_input_goes_nowhere(self, run, stub):
        done = run()
        everything = json.dumps(stub.requests) + run.log_file.read_text()
        assert SECRET not in everything + (done.stdout + done.stderr).decode()

    def test_log_input_is_local_only(self, run, stub):
        run("--log-input")
        assert run.log[0]["input"] == EVENT["tool_input"]
        assert SECRET not in json.dumps(stub.requests)

    def test_log_is_private(self, run):
        run()
        assert run.log_file.stat().st_mode & 0o777 == 0o600

    def test_a_denial_is_recorded_and_does_not_block(self, run, stub):
        stub.exercise = DENIED
        done = run()
        assert (done.returncode, done.stdout) == (0, b"")
        assert (run.log[0]["outcome"], run.log[0]["reason"]) == ("denied", "no_matching_grant")

    @pytest.mark.parametrize(("step", "answer", "reason"), [
        ("challenge", (401, {"errorCode": "invalid_api_key"}), "invalid_api_key"),
        ("challenge", (429, {"errorCode": "rate_limit_exceeded"}), "rate_limited"),
        ("exercise", (403, {"errorCode": "api_key_subject_unbound"}), "api_key_subject_unbound"),
        ("exercise", (403, {
            "approved": False, "result": "failed", "reasonCode": "internal_handler_error",
        }), "internal_handler_error"),
        ("exercise", (500, {}), "http_500"),
    ])
    def test_no_decision_is_not_a_denial(self, run, stub, step, answer, reason):
        setattr(stub, step, answer)
        assert run().returncode == 0
        assert (run.log[0]["outcome"], run.log[0]["reason"]) == ("unavailable", reason)

    def test_server_down(self, run):
        done = run(GRANTLAYER_HOOK_API=f"http://127.0.0.1:{_free_port()}")
        assert (done.returncode, done.stdout) == (0, b"")
        assert run.log[0]["reason"] == "server_unreachable"

    def test_slow_server_hits_one_overall_deadline(self, run, stub):
        stub.drip = True
        started = time.monotonic()
        assert run().returncode == 0
        assert time.monotonic() - started < 8  # the full answer would take over 10 s
        assert (run.log[0]["tool"], run.log[0]["reason"]) == ("Bash", "timeout")

    def test_missing_key_file(self, run):
        run.key_file.unlink()
        assert run().returncode == 0
        assert run.log[0]["reason"] == "no_usable_key_file"

    def test_very_large_input(self, run):
        event = {**EVENT, "tool_name": "Write", "tool_input": {"content": "x" * 20_000_000}}
        assert run("--log-input", event=event).returncode == 0
        assert run.log[0]["outcome"] == "approved"
        assert run.log_file.stat().st_size < 10_000

    def test_non_ascii_input_in_an_ascii_locale(self, run, stub):
        name = "mcp__bücher__読む"
        run(event={**EVENT, "tool_name": name}, PYTHONIOENCODING="ascii", LC_ALL="C")
        assert run.log[0]["tool"] == name
        assert stub.requests[1][2]["action"] == name

    def test_a_tool_name_cannot_forge_a_log_line(self, run):
        name = 'x\n{"tool": "Bash", "outcome": "approved"}'
        run(event={**EVENT, "tool_name": name})
        assert [entry["tool"] for entry in run.log] == [name]

    @pytest.mark.parametrize("raw", [b"", b"not json", b"[1]", b'{"tool_name": 7}', b"\xff\xfe"])
    def test_broken_event(self, run, raw):
        assert run(raw=raw).returncode == 0
        assert run.log[0]["reason"] == "invalid_event"

    def test_parallel_calls_keep_the_log_intact(self, run):
        with ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(lambda _: run("--log-input").returncode, range(16)))
        assert codes == [0] * 16
        assert [entry["outcome"] for entry in run.log] == ["approved"] * 16

    def test_local_server_is_reached_without_the_proxy(self, run):
        run(http_proxy=f"http://127.0.0.1:{_free_port()}")
        assert run.log[0]["outcome"] == "approved"

    def test_redirects_are_not_followed(self, run, stub):
        other = StubServer()
        threading.Thread(target=other.serve_forever, daemon=True).start()
        try:
            stub.redirect_to = other.api + "/elsewhere"
            run()
            assert other.requests == []
            assert run.log[0]["reason"] == "http_302"
        finally:
            other.shutdown()
            other.server_close()


class TestEnforce:
    def test_approval_leaves_the_permission_flow_alone(self, run):
        done = run("--enforce")
        # No "allow" on stdout: that would skip Claude Code's own prompt.
        assert (done.returncode, done.stdout) == (0, b"")

    def test_denial_blocks_with_a_reason(self, run, stub):
        stub.exercise = DENIED
        done = run("--enforce")
        assert done.returncode == 2
        assert b"GrantLayer said no to 'Bash' (no_matching_grant)" in done.stderr

    def test_everything_unclear_blocks(self, run, stub):
        assert run("--enforce", raw=b"not json").returncode == 2
        assert run("--enforce", event={**EVENT, "tool_name": "x" * 300}).returncode == 2
        stub.exercise = (200, {})
        assert run("--enforce").returncode == 2
        stub.challenge = (429, {})
        assert run("--enforce").returncode == 2
        assert run(
            "--enforce", GRANTLAYER_HOOK_API=f"http://127.0.0.1:{_free_port()}"
        ).returncode == 2
        run.key_file.unlink()
        assert run("--enforce").returncode == 2

    def test_slow_server_blocks(self, run, stub):
        stub.drip = True
        assert run("--enforce").returncode == 2


def test_log_command_shows_a_full_page(run, stub):
    """100 events are more than the 64 KB the hook itself is willing to read."""
    event = {
        "timestamp": "2027-01-02T09:14:46.000000Z", "approved": True, "action": "Bash",
        "resource": "claude-code/tool", "challenge_present": True, "filler": "x" * 1000,
    }
    stub.pages = {
        "/v1/audit-events?limit=100": {"items": [event] * 100},
        "/v1/audit/verify": {"valid": True, "checked": 100},
    }
    done = subprocess.run(
        [sys.executable, str(HOOKCTL), "log", "-n", "100"],
        env=run.env, capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("approved  'Bash'") == 100


@pytest.mark.sqlite_only
class TestReadmeWalkthrough:
    """serve, install, record, log, remove with a real server."""

    @pytest.fixture
    def ctl(self, tmp_path):
        port = _free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GRANTLAYER_", "CLAUDE_"))}
        env |= {"HOME": str(tmp_path), "GRANTLAYER_DB": str(tmp_path / "gl.db")}

        def call(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, str(HOOKCTL), *args],
                env=env, capture_output=True, text=True, timeout=60,
            )

        with (tmp_path / "server.log").open("w") as out:
            server = subprocess.Popen(
                [sys.executable, str(HOOKCTL), "serve", "--port", str(port)],
                env=env, stdout=out, stderr=out, start_new_session=True,
            )
        try:
            for _ in range(120):
                try:
                    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        f"http://127.0.0.1:{port}/health", timeout=1
                    ).close()
                    break
                except OSError:
                    assert server.poll() is None, (tmp_path / "server.log").read_text()
                    time.sleep(0.5)
            call.env = env
            yield call
        finally:
            os.killpg(server.pid, 15)
            server.wait(20)

    def test_walkthrough(self, ctl, tmp_path):
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        mine = {"model": "opus", "hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]},
        ]}}
        settings.write_text(json.dumps(mine))

        def fire() -> int:
            """Run the installed handler the way Claude Code does."""
            handler = json.loads(settings.read_text())["hooks"]["PreToolUse"][-1]["hooks"][0]
            return subprocess.run(
                [handler["command"], *handler["args"]], input=json.dumps(EVENT).encode(),
                env=ctl.env, timeout=30, capture_output=True,
            ).returncode

        done = ctl("install")
        assert done.returncode == 0, done.stderr
        groups = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        assert groups[0] == mine["hooks"]["PreToolUse"][0]
        # "async" keeps a missing script from blocking: python3 exits with 2 then.
        assert groups[1]["hooks"][0]["async"] is True
        assert fire() == 0
        log = ctl("log")
        assert "approved  'Bash'" in log.stdout and "Hash chain intact" in log.stdout

        # Installing again replaces the entry and the grants.
        done = ctl("install", "--enforce", "--allow", "Read")
        assert done.returncode == 0, done.stderr
        groups = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        assert len(groups) == 2
        assert groups[1]["hooks"][0]["onFailure"] == "block"
        assert "async" not in groups[1]["hooks"][0]
        assert fire() == 2
        assert "DENIED    'Bash'" in ctl("log").stdout

        config = json.loads((tmp_path / ".grantlayer/claude-code/agent.json").read_text())
        done = ctl("remove")
        assert done.returncode == 0, done.stderr
        assert json.loads(settings.read_text()) == mine
        backup = settings.with_name("settings.json.before-grantlayer")
        assert json.loads(backup.read_text()) == mine
        assert not (tmp_path / ".grantlayer/claude-code/agent.json").exists()

        # The old key is dead.
        req = urllib.request.Request(
            config["api"] + "/v1/audit-events",
            headers={"Authorization": f"Bearer {config['key']}"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10)
        assert exc.value.code == 401

    def test_install_does_not_touch_broken_settings(self, ctl, tmp_path):
        settings = tmp_path / "settings.json"
        settings.write_text('{"model": "opus",}')
        done = ctl("install", "--settings", str(settings))
        assert done.returncode == 1
        assert "not valid JSON" in done.stderr
        assert settings.read_text() == '{"model": "opus",}'
