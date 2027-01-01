"""Guards for cross-test state isolation under ``pytest -n auto``.

Under xdist the scheduler decides which tests share a worker and in which order,
so state one test leaves behind reaches a different victim every night. Each pair
below is a real leaker/victim combination. It is run in the harmful order in a
fresh single-process pytest, so the outcome does not depend on the scheduler.

* Config: the JWT claim tests reload ``core.config`` under a foreign issuer and
  audience and then restore only the environment. The module attributes stayed
  foreign, so every later test that presented a correct token got a 401.
* Environment: several helpers export ``GRANTLAYER_JWT_SECRET`` and never remove
  it, which silently switches later tests from static-token auth to JWT auth.
* Audit chain: events appended with fixed past timestamps fork the chain of the
  database that all tests of a worker share, so a later "intact chain" check
  correctly reported it as broken.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TESTS = "backend/tests/"


def _run_in_order(*node_ids: str) -> subprocess.CompletedProcess:
    """Run the given tests in exactly this order in a separate process."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        for key in list(env):
            if key.startswith("GRANTLAYER_") or key == "_GL_MANAGED_WORKER_DB":
                del env[key]
        env["GRANTLAYER_RUNTIME_MODE"] = "test"
        # conftest derives the shared database path from the temp dir and deletes
        # a stale file there. A private TMPDIR keeps it off this worker's file.
        env["TMPDIR"] = tmp
        return subprocess.run(
            [
                sys.executable, "-m", "pytest", "-q", "--tb=short",
                "-p", "no:cacheprovider", "-p", "no:xdist",
                *(_TESTS + n for n in node_ids),
            ],
            cwd=_REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=150,
        )


class TestLeakerDoesNotReachVictim(unittest.TestCase):
    def _assert_all_pass(self, *node_ids: str) -> None:
        result = _run_in_order(*node_ids)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"{len(node_ids)} passed", result.stdout)

    def test_reloaded_jwt_config_does_not_leak(self):
        self._assert_all_pass(
            "test_gl298_p0_audit_chain_jwt_fixes.py::TestJwtNonStrictBackwardCompat"
            "::test_non_strict_still_rejects_wrong_iss_when_present",
            "test_gl318_api_keys.py::TestApiKeyCrud::test_create_api_key_returns_raw_key",
        )

    def test_exported_jwt_secret_does_not_leak(self):
        self._assert_all_pass(
            "test_gl318_api_keys.py::TestApiKeyCrud::test_create_api_key_returns_raw_key",
            "test_gl228_fastapi_migration_phase1.py::TestGrantsCRUDDemoMode"
            "::test_create_grant_201",
        )

    def test_forked_audit_chain_does_not_leak(self):
        self._assert_all_pass(
            "test_gl400_order_anchor_export.py::TestOrderAnchorExportMode"
            "::test_anchor_mode_matches_build_anchor_export_and_anchored_head",
            "test_gl400_order_anchor_export.py::TestOrderAnchorExportMode"
            "::test_default_order_unchanged_byte_identical",
            "test_gl322_audit_compliance.py::TestAuditVerifyEndpoint"
            "::test_intact_chain_reports_valid_true",
        )


if __name__ == "__main__":
    unittest.main()
