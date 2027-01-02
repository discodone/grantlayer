"""scripts/verify-audit.py must give the same answer with and without the backend.

An outside auditor runs the script without installing GrantLayer and gets the
inline fallback. It has to follow the same fold rule as the backend, or it calls
an intact log broken.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from backend.src.api.routers.audit_compliance import _iter_chain, verify_ndjson_export

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "verify-audit.py"
_MAINNET = _ROOT / "backend" / "tests" / "fixtures" / "mainnet_anchor_chain_prefix.ndjson"


def _run_without_packages(path: pathlib.Path) -> subprocess.CompletedProcess:
    """-S hides site-packages, so the backend import fails like on a clean machine."""
    return subprocess.run(
        [sys.executable, "-I", "-S", str(_SCRIPT), str(path)],
        capture_output=True, text=True, timeout=60,
    )


def _inline(content: str) -> dict:
    spec = importlib.util.spec_from_file_location("verify_audit_under_test", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._verify_inline(content)


class TestVerifyAuditStandalone(unittest.TestCase):
    def test_real_mainnet_log_is_valid_without_packages(self):
        result = _run_without_packages(_MAINNET)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("29 entries verified", result.stdout)

    def test_edited_mainnet_log_is_broken_without_packages(self):
        lines = _MAINNET.read_text().splitlines()
        entry = json.loads(lines[3])
        entry["approved"] = not entry["approved"]
        lines[3] = json.dumps(entry)
        with tempfile.TemporaryDirectory() as folder:
            edited = pathlib.Path(folder) / "edited.ndjson"
            edited.write_text("\n".join(lines))
            result = _run_without_packages(edited)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"Chain broken at entry: {entry['id']}", result.stdout)

    def test_fallback_agrees_with_backend_on_null_and_set_fields(self):
        records = [
            {"id": "1", "approved": True, "scope": None, "reason_code": None, "constraint_violation": None},
            {"id": "2", "approved": False, "reason_code": "grant_expired", "constraint_violation": None},
            {"id": "3", "approved": False, "reason_code": "", "constraint_violation": "max_amount"},
        ]
        content = "\n".join(
            json.dumps({**record, "_prev_hash": prev, "_chain_hash": entry_hash})
            for record, prev, entry_hash in _iter_chain(records)
        )
        self.assertTrue(verify_ndjson_export(content)["valid"])
        self.assertTrue(_inline(content)["valid"])


if __name__ == "__main__":
    unittest.main()
