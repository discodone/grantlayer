#!/usr/bin/env python3
"""Set up, inspect and remove the GrantLayer hook for Claude Code.

  hookctl.py serve     start a local GrantLayer server on 127.0.0.1
  hookctl.py install   create a key and a grant, add the hook to Claude Code
  hookctl.py log       show the recorded tool calls and check the hash chain
  hookctl.py remove    take the hook out again, revoke its key and grants

For a server you already run, set GRANTLAYER_HOOK_API and GRANTLAYER_ADMIN_TOKEN.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError

import pretooluse_witness as hook

HOOK_SCRIPT = Path(hook.__file__).resolve()
REPO_ROOT = HOOK_SCRIPT.parents[2]
KEY_FILE = Path(hook.KEY_FILE)
SERVER_FILE = Path(hook.HOME_DIR) / "server.json"
ADMIN_ID = "local-admin"
GRANT_DAYS = 365


class Problem(Exception):
    """Something the user has to fix; shown without a traceback."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Write via a temporary file, so a crash never leaves half a file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def read_json(path: Path) -> dict:
    """Read a JSON object; a missing or empty file counts as {}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise Problem(f"{path} is not valid JSON ({exc}). Nothing was changed.") from exc
    if not isinstance(data, dict):
        raise Problem(f"{path} does not hold a JSON object. Nothing was changed.")
    return data


def call(api: str, method: str, path: str, token: str, body: dict | None = None) -> dict:
    try:
        status, answer = hook.post(
            api, path, token, body, timeout=15, method=method, max_bytes=10_000_000,
        )
    except (URLError, OSError, ValueError) as exc:
        raise Problem(f"No GrantLayer server at {api}. Start it with: hookctl.py serve") from exc
    if status not in (200, 201):
        why = answer.get("reason") or answer.get("errorCode") or "no details"
        raise Problem(f"{method} {path} failed with HTTP {status}: {why}", status)
    return answer


def admin_jwt(api: str) -> str:
    secret = os.environ.get("GRANTLAYER_ADMIN_TOKEN") or read_json(SERVER_FILE).get("adminToken")
    if not secret:
        raise Problem(
            "No admin token. Start the local server with: hookctl.py serve\n"
            "For a server you already run, set GRANTLAYER_HOOK_API and GRANTLAYER_ADMIN_TOKEN."
        )
    credentials = {"operator_id": ADMIN_ID, "secret": secret}
    return str(call(api, "POST", "/v1/auth/token", "", credentials)["access_token"])


def api_from(config: dict) -> str:
    return str(os.environ.get("GRANTLAYER_HOOK_API") or config.get("api") or hook.DEFAULT_API)


# --- Claude Code settings ------------------------------------------------------


def default_settings() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return Path(base) / "settings.json"


def is_ours(handler: object) -> bool:
    if not isinstance(handler, dict):
        return False
    parts = [handler.get("command"), *(handler.get("args") or [])]
    return any(HOOK_SCRIPT.name in str(part) for part in parts)


def without_our_hook(settings: dict) -> bool:
    """Drop our handler from settings in place, keep everything else."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict) or not isinstance(hooks.get("PreToolUse"), list):
        return False
    groups = hooks["PreToolUse"]
    found = False
    for group in list(groups):
        handlers = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(handlers, list) or not any(map(is_ours, handlers)):
            continue
        found = True
        group["hooks"] = [h for h in handlers if not is_ours(h)]
        if not group["hooks"]:
            groups.remove(group)
    if found and not groups:
        del hooks["PreToolUse"]
        if not hooks:
            del settings["hooks"]
    return found


def hook_entry(enforce: bool, log_input: bool) -> dict:
    handler: dict = {
        "type": "command",
        "command": sys.executable,
        "args": [str(HOOK_SCRIPT)],
        "timeout": 10,
    }
    if log_input:
        handler["args"].append("--log-input")
    if enforce:
        handler["args"].append("--enforce")
        handler["onFailure"] = "block"
    else:
        # In the background, Claude Code neither waits for the hook nor lets it
        # block. Without this, deleting this checkout would block every tool
        # call: Python exits with 2 when the script file is missing.
        handler["async"] = True
    return {"matcher": "*", "hooks": [handler]}


def save_settings(path: Path, settings: dict, backup: bool = False) -> None:
    path = path.resolve()  # keep a symlinked settings file a symlink
    mode = 0o600
    if path.exists():
        mode = path.stat().st_mode & 0o777
    if backup and path.exists():
        shutil.copy2(path, path.with_name(path.name + ".before-grantlayer"))
    write_private(path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n", mode)


# --- Commands ------------------------------------------------------------------


def serve(args: argparse.Namespace) -> int:
    server = read_json(SERVER_FILE)
    if not server:
        server = {"adminToken": secrets.token_urlsafe(32), "jwtSecret": secrets.token_urlsafe(48)}
    server["api"] = f"http://127.0.0.1:{args.port}"
    write_private(SERVER_FILE, json.dumps(server, indent=2) + "\n")
    env = {
        **os.environ,
        "GRANTLAYER_RUNTIME_MODE": "local",
        "GRANTLAYER_HOST": "127.0.0.1",
        "GRANTLAYER_PORT": str(args.port),
        "GRANTLAYER_REQUIRE_ADMIN_TOKEN": "true",
        "GRANTLAYER_ADMIN_TOKEN": server["adminToken"],
        "GRANTLAYER_JWT_ALGORITHM": "HS256",
        "GRANTLAYER_JWT_SECRET": server["jwtSecret"],
    }
    print(f"GrantLayer on {server['api']}. Stop it with Ctrl+C.", flush=True)
    try:
        return subprocess.call([sys.executable, "-m", "backend"], cwd=REPO_ROOT, env=env)
    except KeyboardInterrupt:
        return 0


def revoke(config: dict) -> None:
    """Revoke the key and grants that install created."""
    managed = config.get("managed")
    if not managed:
        return
    api = api_from(config)
    jwt = admin_jwt(api)
    body = {"revokedBy": ADMIN_ID, "reason": "Claude Code hook removed or reinstalled"}
    steps: list[tuple[str, str, dict | None]] = [
        ("POST", f"/v1/grants/{grant_id}/revoke", body) for grant_id in managed["grantIds"]
    ]
    steps.append(("DELETE", f"/v1/api-keys/{managed['keyId']}", None))
    for method, path, payload in steps:
        try:
            call(api, method, path, jwt, payload)
        except Problem as exc:
            if exc.status not in (404, 409):  # already gone is fine
                raise


def install(args: argparse.Namespace) -> int:
    settings = read_json(args.settings)  # fail before creating anything
    tools = [t.strip() for t in args.allow.split(",") if t.strip()]
    old = read_json(KEY_FILE)
    api = api_from(read_json(SERVER_FILE))
    jwt = admin_jwt(api)
    subject = hook.DEFAULT_SUBJECT
    key = call(api, "POST", "/v1/api-keys", jwt, {
        "name": subject, "scopes": ["read_write"], "subjectId": subject,
    })
    now = datetime.now(timezone.utc)
    until = now + timedelta(days=GRANT_DAYS)
    grants = [
        call(api, "POST", "/v1/grants", jwt, {
            "subjectId": subject, "role": hook.ROLE, "action": tool, "resource": hook.RESOURCE,
            "validFrom": now.isoformat(), "validUntil": until.isoformat(),
            "createdBy": ADMIN_ID, "reason": "Claude Code hook",
        })["id"]
        for tool in tools
    ]
    write_private(KEY_FILE, json.dumps({
        "api": api, "key": key["key"], "subjectId": subject,
        "managed": {"keyId": key["id"], "grantIds": grants},
    }, indent=2) + "\n")
    reinstall = without_our_hook(settings)
    settings.setdefault("hooks", {}).setdefault("PreToolUse", []).append(
        hook_entry(args.enforce, args.log_input)
    )
    save_settings(args.settings, settings, backup=not reinstall)
    revoke(old)
    print(f"Hook added to {args.settings} ({'enforce' if args.enforce else 'record-only'} mode).")
    print(f"Allowed tools: {', '.join(tools) or 'none'}, until {until.date()}.")
    print("Use Claude Code as usual, then run: hookctl.py log")
    return 0


def show_log(args: argparse.Namespace) -> int:
    config = read_json(KEY_FILE) or read_json(SERVER_FILE)
    api = api_from(config)
    token = config.get("key") or admin_jwt(api)
    # Newest first; other events (key created, grant issued) are left out.
    events = [
        e for e in call(api, "GET", "/v1/audit-events?limit=100", token).get("items", [])
        if e["resource"] == hook.RESOURCE and e["challenge_present"]
    ]
    for event in reversed(events[: args.lines]):
        verdict = "approved" if event["approved"] else "DENIED  "
        print(f"{event['timestamp'][:19]}Z  {verdict}  {event['action']!r}")
    if not events:
        print("No tool calls recorded yet.")
    chain = call(api, "GET", "/v1/audit/verify", token)
    if not chain.get("valid"):
        print(f"Hash chain BROKEN at event {chain.get('broken_at')}.")
        return 1
    print(f"Hash chain intact, {chain['checked']} events checked.")
    return 0


def remove(args: argparse.Namespace) -> int:
    settings = read_json(args.settings)
    if without_our_hook(settings):
        save_settings(args.settings, settings)
        print(f"Hook removed from {args.settings}.")
    else:
        print(f"No GrantLayer hook in {args.settings}.")
    config = read_json(KEY_FILE)
    if config.get("managed"):
        try:
            revoke(config)
        except Problem as exc:
            raise Problem(
                f"The key is not revoked yet: {exc}\nRun remove again once that is fixed."
            ) from exc
        KEY_FILE.unlink()
        print("Key and grants revoked.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="hookctl.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_serve = sub.add_parser("serve", help="start a local server")
    p_serve.add_argument("--port", type=int, default=8765)
    p_install = sub.add_parser("install", help="add the hook to Claude Code")
    p_install.add_argument(
        "--enforce", action="store_true", help="block tool calls GrantLayer does not approve",
    )
    p_install.add_argument(
        "--allow", default="*", metavar="TOOLS",
        help='tools to grant, e.g. "Read,Grep,Bash" (exact names; default: all)',
    )
    p_install.add_argument(
        "--log-input", action="store_true",
        help="also write commands, paths and file contents to the local log",
    )
    p_log = sub.add_parser("log", help="show recorded tool calls")
    p_log.add_argument("-n", dest="lines", type=int, default=20, help="how many (max. 100)")
    p_remove = sub.add_parser("remove", help="take the hook out again")
    for p in (p_install, p_remove):
        p.add_argument(
            "--settings", type=Path, default=default_settings(),
            help="Claude Code settings file (default: %(default)s)",
        )
    args = parser.parse_args()
    commands = {"serve": serve, "install": install, "log": show_log, "remove": remove}
    try:
        return commands[args.command](args)
    except Problem as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
