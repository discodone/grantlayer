"""Throwaway local GrantLayer instance for the SDK end-to-end contract tests.

Starts the real ASGI app under uvicorn on a free loopback port, with its own
temporary SQLite database, keyring and random secrets. No GRANTLAYER_* variable of
the calling process reaches the instance. Grants are signed with the local demo
key, as in every other test.

From Python::

    with LocalInstance() as instance:
        client = GrantLayerClient(instance.base_url)
        client.authenticate("operator-a", instance.admin_token)

From another language, run this file: it prints one JSON line
``{"baseUrl": ..., "adminToken": ...}`` once the instance answers, and shuts the
instance down when its standard input closes.
"""

from __future__ import annotations

import json
import os
import pathlib
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_STARTUP_TIMEOUT_SECONDS = 60


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalInstance:
    """Context manager around one uvicorn subprocess."""

    def __init__(self, **overrides: str) -> None:
        self._overrides = overrides
        self._tmp: tempfile.TemporaryDirectory | None = None
        self._process: subprocess.Popen | None = None
        self._log_path = pathlib.Path()
        self.admin_token = secrets.token_hex(32)
        self.base_url = ""

    def _env(self, tmp: str) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GRANTLAYER_") and key != "DATABASE_URL"
        }
        env.update(
            {
                "GRANTLAYER_RUNTIME_MODE": "test",
                "GRANTLAYER_DB": os.path.join(tmp, "instance.db"),
                "GRANTLAYER_SIGNING_KEYRING_DIR": os.path.join(tmp, "keyring"),
                "GRANTLAYER_ALLOW_PLAINTEXT_PRIVATE_KEY_FILE": "true",
                "GRANTLAYER_ADMIN_TOKEN": self.admin_token,
                "GRANTLAYER_ENABLE_OPERATOR_MODEL": "true",
                "GRANTLAYER_JWT_ALGORITHM": "HS256",
                "GRANTLAYER_JWT_SECRET": secrets.token_hex(32),
                "GRANTLAYER_RATE_LIMIT_AUTH": "10000",
                "GRANTLAYER_RATE_LIMIT_API": "10000",
                "GRANTLAYER_RATE_LIMIT_EXERCISE": "10000",
            }
        )
        env.update(self._overrides)
        return env

    def start(self) -> "LocalInstance":
        self._tmp = tempfile.TemporaryDirectory(prefix="grantlayer-sdk-e2e-")
        port = _free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self._log_path = pathlib.Path(self._tmp.name) / "server.log"
        with open(self._log_path, "wb") as log:
            self._process = subprocess.Popen(
                [sys.executable, __file__, "--serve", str(port)],
                cwd=REPO_ROOT,
                env=self._env(self._tmp.name),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        try:
            self._wait_until_ready()
        except BaseException:
            self.stop()
            raise
        return self

    def _wait_until_ready(self) -> None:
        assert self._process is not None
        # Loopback only: a proxy from the environment must not be consulted.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(f"instance exited during startup:\n{self.log()}")
            try:
                with opener.open(f"{self.base_url}/readiness", timeout=2):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        raise RuntimeError(f"instance not ready in time:\n{self.log()}")

    def log(self) -> str:
        return self._log_path.read_text(errors="replace")[-4000:]

    def stop(self) -> None:
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            self._process = None
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def __enter__(self) -> "LocalInstance":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()


def _serve(port: int) -> None:
    sys.path.insert(0, str(REPO_ROOT))
    import uvicorn

    from backend.src.core import rate_limiter

    # The free tier allows 60 requests a minute per address and no setting raises
    # it; an end-to-end scenario needs more.
    rate_limiter.TIER_LIMITS["free"] = 10_000
    uvicorn.run("backend.src.api.app:app", host="127.0.0.1", port=port, log_level="warning")


def main() -> None:
    if sys.argv[1:2] == ["--serve"]:
        _serve(int(sys.argv[2]))
        return
    with LocalInstance() as instance:
        print(
            json.dumps({"baseUrl": instance.base_url, "adminToken": instance.admin_token}),
            flush=True,
        )
        sys.stdin.read()


if __name__ == "__main__":
    main()
