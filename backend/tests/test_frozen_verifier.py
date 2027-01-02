"""The split-out anchor verifier must behave exactly like the script it replaced.

fixtures/legacy_verify_anchor.py is the unchanged script from before the split.
Old and new run on the same logs and must give the same exit code and the same
output, except for these intended changes, which _expected() spells out exactly:
  * new WARNING lines on stderr, and a HINT line when the log is longer than the
    anchor;
  * a clean failure where the old script crashed on a line that is no JSON object;
  * the block time in the report, and the payload time no longer called "anchored
    at";
  * the new option --allow-longer-log in the help text.

This file uses only the standard library and no GrantLayer code, so that it runs
on every supported Python without installing anything:

    python3 -m unittest backend.tests.test_frozen_verifier
"""

from __future__ import annotations

import ast
import collections
import contextlib
import copy
import hashlib
import hmac
import importlib.util
import io
import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from backend.tests.test_mainnet_anchor_heads import _MAINNET_ANCHORS

_HERE = pathlib.Path(__file__).resolve()
_ROOT = _HERE.parents[2]
_FIXTURES = _HERE.parent / "fixtures"
_LEGACY = _FIXTURES / "legacy_verify_anchor.py"
_LEGACY_SHA256 = "5551fd12eecbdf987a319a5e11148b1dc2075564d53a2bc32a09cd958332e32f"
_WRAPPER = _ROOT / "scripts" / "verify-anchor.py"
_VERIFIER = _ROOT / "scripts" / "anchor_verifier" / "verify_anchor.py"
_BUNDLE_BUILDER = _ROOT / "scripts" / "build_agent_evidence_bundle.py"
_MAINNET_LOG = _FIXTURES / "mainnet_anchor_chain_prefix.ndjson"

_GENESIS = "0" * 64
_LABEL = "923350"
_TX = "ab" * 32
_TIME = "2026-07-14T11:18:01.574059Z"
_KEY = "test-hmac-key"
_BLOCK = {"tx_timestamp": 1784390921, "block_height": 13694777}
_BLOCK_TIME = "2026-07-18T16:08:41Z (block 13694777, independent of GrantLayer)"


def _expected(old_out: str, old_err: str) -> tuple[str, str]:
    """What the new script must print where the old one printed this."""
    out = re.sub(
        r"^  anchored at    : (.*)$",
        lambda m: f"  block time     : {_BLOCK_TIME}\n"
        f"  payload time   : {m[1]} (GrantLayer's own clock, no proof)",
        old_out, flags=re.M,
    ).replace("rewritten since the anchor time.", "rewritten since the block time.")
    longer = re.search(r"count mismatch: (\d+) data lines but chain attests s=(\d+) ", old_err)
    if longer and 0 < int(longer[2]) < int(longer[1]):
        old_err += ("HINT: if the log only grew since this anchor, use --allow-longer-log "
                    f"to check the first {longer[2]} entries\n")
    return out, old_err


def _without_new_option(text: str) -> str:
    """Help and usage text on one line, without the new option."""
    text = " ".join(text.split()).replace(" [--allow-longer-log]", "")
    return text.replace(" --allow-longer-log Accept a log that grew since the anchor: "
                        "check only the entries it covers", "")


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Koios:
    """A local HTTP server in place of Koios. ``metadata`` maps tx id -> payload,
    ``tx_info`` is the answer to every question about a transaction's block."""

    def __init__(self) -> None:
        self.metadata: dict = {}
        self.tx_info: object = [_BLOCK]
        koios = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                tx = body["_tx_hashes"][0]
                rows = []
                if self.path == "/tx_metadata" and tx in koios.metadata:
                    rows = [{"tx_hash": tx, "metadata": {_LABEL: koios.metadata[tx]}}]
                elif self.path == "/tx_info":
                    rows = koios.tx_info
                self._send(rows)

            def do_GET(self):
                self._send(
                    [{"tx_hash": tx, "block_height": 7} for tx in koios.metadata]
                )

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _canonical(entry: dict) -> str:
    """A third, independent copy of the rule, used only to build test logs."""
    kept = {
        k: v for k, v in entry.items()
        if k[:1] != "_" and not (v is None and k in ("reason_code", "constraint_violation"))
    }
    return json.dumps(kept, sort_keys=True)


def _stamp(entries: list[dict]) -> tuple[list[dict], list[str]]:
    """Return (entries with their chain fields, all entry hashes)."""
    prev, out, hashes = _GENESIS, [], []
    for entry in entries:
        digest = hashlib.sha256((prev + _canonical(entry)).encode()).hexdigest()
        out.append({**entry, "_chain_hash": digest, "_prev_hash": prev})
        hashes.append(digest)
        prev = digest
    return out, hashes


def _manifest(hashes: list[str]) -> dict:
    return {
        "_type": "manifest",
        "_entry_count": len(hashes),
        "_final_hash": hashes[-1],
        "_hmac_signature": hmac.new(
            _KEY.encode(), "\n".join(hashes).encode(), hashlib.sha256
        ).hexdigest(),
    }


def _entries(count: int) -> list[dict]:
    return [
        {"id": f"e{n}", "seq": n, "action": "read", "approved": True,
         "reason": "Prüfung ✓", "matched_grant_id": None, "reason_code": None}
        for n in range(1, count + 1)
    ]


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.koios = _Koios()
        cls.addClassCleanup(cls.koios.close)
        cls.old = _load(_LEGACY, "legacy_verify_anchor")
        cls.new = _load(_WRAPPER, "wrapper_verify_anchor")

    def setUp(self) -> None:
        self.koios.metadata = {}
        self.koios.tx_info = [_BLOCK]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.log = self.dir / "export.ndjson"

    def write(self, lines: list) -> None:
        """Write a log. Strings are written as they are, everything else as JSON."""
        text = [ln if isinstance(ln, str) else json.dumps(ln) for ln in lines]
        self.log.write_text("\n".join(text) + "\n", encoding="utf-8")

    def anchor(self, h: object, s: object, t: object = _TIME) -> None:
        self.koios.metadata = {_TX: {"h": h, "s": s, "t": t}}

    def run_main(self, module, *args: str) -> tuple[object, str, str]:
        """Return (exit code, stdout, stderr). A crash gives its exception name."""
        out, err = io.StringIO(), io.StringIO()
        code: object
        with mock.patch.dict(os.environ, {"KOIOS_BASE_URL": self.koios.url}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = module.main(list(args))
            except SystemExit as exc:
                code = exc.code
            except Exception as exc:  # noqa: BLE001 - the crash itself is the result
                code = type(exc).__name__
        return code, out.getvalue(), err.getvalue()

    def run_new(self, *extra: str) -> tuple[object, str, str]:
        return self.run_main(
            self.new, "--ndjson", str(self.log), "--tx-id", _TX, *extra
        )

    def assert_same(self, *args: str) -> tuple[object, str, str]:
        """Run old and new with ``args`` and compare them. Returns the old result."""
        old_code, old_out, old_err = self.run_main(self.old, *args)
        new_code, new_out, new_err = self.run_main(self.new, *args)
        rest = [ln for ln in new_err.splitlines(True) if not ln.startswith("WARNING: ")]
        if old_code == "AttributeError":  # the old crash on a line that is no object
            self.assertEqual(new_code, 1)
            self.assertEqual(new_out, "")
            self.assertRegex("".join(rest), r"\AFAILED: line \d+: not a JSON object.*\n\Z")
        elif "usage: " in old_out + old_err:
            self.assertEqual(
                (new_code, _without_new_option(new_out), _without_new_option(new_err)),
                (old_code, " ".join(old_out.split()), " ".join(old_err.split())))
        else:
            self.assertEqual((new_code, new_out, "".join(rest)),
                             (old_code, *_expected(old_out, old_err)))
        return old_code, old_out, old_err

    def assert_same_log(self, *extra: str) -> tuple[object, str, str]:
        return self.assert_same("--ndjson", str(self.log), "--tx-id", _TX, *extra)


class TestFixtureIsUnchanged(unittest.TestCase):
    def test_legacy_script_is_the_original(self):
        digest = hashlib.sha256(_LEGACY.read_bytes()).hexdigest()
        self.assertEqual(digest, _LEGACY_SHA256, "never edit the legacy fixture")


class TestFrozenProfile(_Base):
    def test_profile_values(self):
        """These values are in the past of every published anchor."""
        self.assertEqual(
            self.new.PROFILE._asdict(),
            {
                "name": "grantlayer-export-v1",
                "genesis": "0" * 64,
                "anchor_label": "923350",
                "unhashed_prefix": "_",
                "chain_fields": {"_chain_hash", "_prev_hash"},
                "manifest_fields": {
                    "_type", "_entry_count", "_final_hash", "_hmac_signature"},
                "forward_only_when_null": ("constraint_violation", "reason_code"),
                "separators": (", ", ": "),
            },
        )

    def test_profile_cannot_be_changed_at_runtime(self):
        with self.assertRaises(AttributeError):
            self.new.PROFILE.genesis = "1" * 64

    def test_golden_vectors_byte_for_byte(self):
        vectors = json.loads((_FIXTURES / "fold_golden_vectors.json").read_text("utf-8"))
        self.assertEqual(len(vectors["single_entry_vectors"]), 6)
        self.assertEqual(len(vectors["chain_vectors"]), 2)
        for v in vectors["single_entry_vectors"]:
            with self.subTest(vector=v["name"]):
                canonical = self.new.entry_canonical(v["entry"])
                self.assertEqual(canonical.encode(), v["expected_canonical"].encode())
        for v in vectors["chain_vectors"]:
            with self.subTest(vector=v["name"]):
                self.assertEqual(
                    self.new.recompute_head(v["chain"]),
                    {"final_hash": v["expected_final_hash"],
                     "entry_count": v["expected_entry_count"]},
                )


class TestMainnetAnchors(_Base):
    def test_anchors_1_to_4_verify(self):
        lines = _MAINNET_LOG.read_text("utf-8").splitlines()
        self.assertEqual(len(lines), 29)
        self.assertEqual([a[2] for a in _MAINNET_ANCHORS], [7, 17, 25, 29])
        for epoch, tx, s, h in _MAINNET_ANCHORS:
            with self.subTest(anchor=epoch):
                self.write(lines[:s])
                self.koios.metadata = {tx: {"h": h, "s": s, "t": _TIME}}
                args = ("--ndjson", str(self.log), "--tx-id", tx, "--network", "mainnet")
                code, out, err = self.assert_same(*args)
                self.assertEqual((code, err), (0, ""))
                self.assertIn(h, out)
                self.assertEqual(self.run_main(self.new, *args)[2], "")  # no warnings


class TestOldAgainstNew(_Base):
    def test_hand_written_cases(self):
        good, hashes = _stamp(_entries(5))
        footer = _manifest(hashes)
        edited = copy.deepcopy(good)
        edited[2]["approved"] = False
        plain = _entries(5)  # no chain fields: only the head can show an edit
        plain_edited = copy.deepcopy(plain)
        plain_edited[2]["approved"] = False
        cases = {  # name: (lines, expected exit code of the old script)
            "valid": (good + [footer], 0),
            "valid without footer": (good, 0),
            "valid without chain fields": (plain, 0),
            "edited": (edited + [footer], 1),
            "edited without chain fields": (plain_edited, 1),
            "shortened": (good[:-1] + [footer], 1),
            "shortened without footer": (good[:-1], 1),
            "first entry missing": (good[1:], 1),
            "reordered": ([good[1], good[0], *good[2:], footer], 1),
            "reordered without chain fields": ([plain[1], plain[0], *plain[2:]], 1),
            "longer": (_stamp(_entries(6))[0], 1),
            "entry after footer": (good[:4] + [footer, good[4]], 1),
            "two footers": (good + [footer, footer], 0),
            "blank lines": (["", good[0], "  ", *good[1:], ""], 0),
            "broken JSON": ([good[0], "{", *good[1:]], 1),
            "only a footer": ([footer], 1),
            "empty": ([""], 1),
        }
        self.anchor(hashes[-1], 5)
        for name, (lines, expected) in cases.items():
            for extra in ((), ("--hmac-key", _KEY), ("--hmac-key", "wrong")):
                with self.subTest(case=name, extra=extra):
                    self.write(lines)
                    code, _, _ = self.assert_same_log(*extra)
                    if not extra:
                        self.assertEqual(code, expected)

    def test_chain_answers(self):
        good, hashes = _stamp(_entries(3))
        self.write(good)
        for payload in (
            {"h": "a" * 64, "s": 3, "t": _TIME}, {"h": hashes[-1], "s": "3", "t": _TIME},
            {"h": hashes[-1], "s": 3}, {}, [], None, "text",
            {"h": hashes[-1], "s": 3, "t": _TIME, "v": 2},
        ):
            with self.subTest(payload=payload):
                self.koios.metadata = {_TX: payload}
                self.assert_same_log()
        self.koios.metadata = {}
        self.assertEqual(self.assert_same_log()[0], 1)

    def test_options(self):
        self.koios.metadata = {_TX: {}}
        for args in (
            ("--help",), (), ("--tx-id", _TX), ("--ndjson", "x"), ("--nope",),
            ("--discover",), ("--discover", "--network", "mainnet"),
            ("--discover", "--network", "other"),
            ("--ndjson", str(self.dir / "missing.ndjson"), "--tx-id", _TX),
        ):
            with self.subTest(args=args):
                self.assert_same(*args)

    def test_chain_unreachable(self):
        good, _ = _stamp(_entries(1))
        self.write(good)
        with mock.patch.object(self.koios, "url", "http://127.0.0.1:1"):
            self.assertEqual(self.assert_same_log()[0], 1)

    def test_as_a_command(self):
        """As a real process, the way a third party runs it."""
        good, hashes = _stamp(_entries(3))
        self.anchor(hashes[-1], 3)
        env = {**os.environ, "KOIOS_BASE_URL": self.koios.url, "PYTHONIOENCODING": "utf-8"}
        for lines, expected in ((good, 0), (good[:2], 1)):
            self.write(lines)
            old, new = (
                subprocess.run(
                    [sys.executable, str(script), "--ndjson", str(self.log), "--tx-id", _TX],
                    capture_output=True, env=env, timeout=60,
                )
                for script in (_LEGACY, _WRAPPER)
            )
            self.assertEqual(old.returncode, expected, old.stderr)
            self.assertEqual(
                (new.returncode, new.stdout.decode(), new.stderr.decode()),
                (old.returncode, *_expected(old.stdout.decode(), old.stderr.decode())))

    def test_random_logs(self):
        """600 random logs from a fixed seed, most of them damaged."""
        rng = random.Random(923350)
        seen: collections.Counter = collections.Counter()
        for number in range(600):
            lines, hashes = _random_log(rng)
            self.write(lines)
            self.anchor(
                rng.choice(hashes) if rng.random() < 0.1 else hashes[-1],
                len(hashes) + (rng.choice((-1, 1)) if rng.random() < 0.1 else 0),
            )
            extra = rng.choice(((), (), ("--hmac-key", _KEY), ("--hmac-key", "wrong")))
            with self.subTest(number=number):
                code, _, err = self.assert_same_log(*extra)
            seen[code if code in (0, "AttributeError") else " ".join(err.split()[:1])] += 1
            for reason in ("_prev_hash linkage", "_chain_hash mismatch", "count mismatch",
                           "head mismatch", "HMAC manifest", "invalid JSON"):
                seen[reason] += reason in err
        # The comparison means little if the random logs miss whole outcomes.
        for outcome in (0, "AttributeError", "_prev_hash linkage", "_chain_hash mismatch",
                        "count mismatch", "head mismatch", "HMAC manifest", "invalid JSON"):
            self.assertGreaterEqual(seen[outcome], 5, f"{outcome}: {dict(seen)}")


def _random_value(rng: random.Random, depth: int = 0) -> object:
    kind = rng.randrange(9 if depth < 2 else 7)
    if kind == 0:
        return None
    if kind == 1:
        return rng.random() < 0.5
    if kind == 2:
        return rng.choice((0, -1, 2**63, 10**40, rng.randrange(10**6)))
    if kind == 3:
        return rng.choice((0.1, -0.0, 1e300, 5e-324, 1e16, rng.random()))
    if kind < 7:
        alphabet = 'aZ0 _"\\/\n\t\x00\x7fäß€\u2028😀\ud800'
        return "".join(rng.choice(alphabet) for _ in range(rng.randrange(8)))
    if kind == 7:
        return [_random_value(rng, depth + 1) for _ in range(rng.randrange(3))]
    return {rng.choice(("_a", "b", "ä", "")): _random_value(rng, depth + 1)
            for _ in range(rng.randrange(3))}


def _random_log(rng: random.Random) -> tuple[list, list[str]]:
    """Return (lines, hashes of the undamaged log)."""
    fields = ("id", "seq", "action", "approved", "reason", "scope", "tenant_id",
              "reason_code", "constraint_violation", "ümlaut", "")
    entries = [
        {key: _random_value(rng) for key in rng.sample(fields, rng.randrange(1, 8))}
        for _ in range(rng.randrange(1, 9))
    ]
    stamped, hashes = _stamp(entries)
    lines: list = stamped if rng.random() < 0.6 else entries
    if rng.random() < 0.5:
        lines = [*lines, _manifest(hashes)]
    lines = copy.deepcopy(lines)
    for _ in range(rng.choice((0, 0, 1, 1, 2, 3))):
        at = rng.randrange(len(lines))
        line = lines[at]
        damage = rng.randrange(10)
        if damage == 0 and isinstance(line, dict):
            line[rng.choice(fields)] = _random_value(rng)
        elif damage == 1 and len(lines) > 1:
            del lines[at]
        elif damage == 2:
            lines.insert(rng.randrange(len(lines) + 1), copy.deepcopy(line))
        elif damage == 3:
            rng.shuffle(lines)
        elif damage == 4 and isinstance(line, dict):
            line["_note"] = _random_value(rng)
        elif damage == 5 and isinstance(line, dict) and line:
            key = rng.choice(list(line))  # the same key twice, the original value last
            lines[at] = f"{{{json.dumps(key)}: 1, {json.dumps(line)[1:]}"
        elif damage == 6:
            lines.insert(at, rng.choice(("[]", "1", "null", '"text"', "true", '[{"a": 1}]')))
        elif damage == 7:
            lines.insert(at, rng.choice(("{", "", "   ", "{'a': 1}", "\ufeff{}", "{}x")))
        elif damage == 8 and isinstance(line, dict):
            line.pop(rng.choice(("_chain_hash", "_prev_hash")), None)
        elif damage == 9 and isinstance(line, dict):
            line[rng.choice(("_chain_hash", "_prev_hash"))] = rng.choice(("0" * 64, 5, ""))
    return lines, hashes


class TestNotAnObject(_Base):
    def test_fails_cleanly_and_names_the_line(self):
        good, hashes = _stamp(_entries(2))
        self.anchor(hashes[-1], 2)
        for raw in ("[]", "1", "null", '"text"', "true"):
            with self.subTest(raw=raw):
                self.write([good[0], raw, good[1]])
                self.assertEqual(self.assert_same_log()[0], "AttributeError")
                self.assertEqual(
                    self.run_new(),
                    (1, "", "FAILED: line 2: not a JSON object, so not a log entry\n"),
                )


class TestWarnings(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.good, hashes = _stamp(_entries(4))
        self.footer = _manifest(hashes)
        self.anchor(hashes[-1], 4)

    def warnings(self, lines: list) -> list[str]:
        self.write(lines)
        code, _, err = self.run_new()
        self.assertEqual(code, 0, err)
        self.assert_same_log()
        return err.splitlines()

    def test_clean_log_has_none(self):
        self.assertEqual(self.warnings([*self.good, self.footer]), [])

    def test_unhashed_field(self):
        self.good[1]["_note"] = "approved"
        self.good[3]["_note"] = "approved"
        self.assertEqual(self.warnings(self.good), [
            'WARNING: line 2 and 1 more: key "_note" is not hashed, '
            "the anchor does not cover it"])

    def test_manifest_field_on_an_entry_and_unknown_field_on_the_manifest(self):
        self.good[0]["_final_hash"] = "x"
        self.footer["_note"] = "x"
        found = self.warnings([*self.good, self.footer])
        self.assertEqual(len(found), 2)
        self.assertIn('line 1: key "_final_hash"', found[0])
        self.assertIn('line 5: key "_note"', found[1])

    def test_duplicate_key(self):
        raw = json.dumps(self.good[2])
        self.good[2] = '{"approved": false, ' + raw[1:]
        self.assertEqual(self.warnings(self.good), [
            'WARNING: line 3: key "approved" appears more than once, '
            "only the last value counts"])

    def test_duplicate_key_in_a_nested_object(self):
        entry = {"id": "e1", "data": {"a": 2}}
        stamped, hashes = _stamp([entry])
        self.anchor(hashes[-1], 1)
        raw = json.dumps(stamped[0]).replace('{"a": 2}', '{"a": 1, "a": 2}')
        self.assertEqual(len(self.warnings([raw])), 1)

    def test_nested_underscore_field_is_hashed_and_gives_no_warning(self):
        stamped, hashes = _stamp([{"id": "e1", "data": {"_a": 1}}])
        self.anchor(hashes[-1], 1)
        self.assertEqual(self.warnings(stamped), [])
        stamped[0]["data"]["_a"] = 2
        self.write(stamped)
        self.assertEqual(self.run_new()[0], 1)

    def test_key_cannot_write_control_characters(self):
        self.good[0]["_\x1b[2K\nVERIFIED"] = 1
        found = self.warnings(self.good)
        self.assertEqual(len(found), 1)
        self.assertNotIn("\x1b", found[0])

    def test_many_warnings_are_cut(self):
        self.good[0].update({f"_x{n}": n for n in range(50)})
        found = self.warnings(self.good)
        self.assertEqual(len(found), 21)
        self.assertEqual(found[-1], "WARNING: 30 more warnings not shown")

    def test_shown_before_a_failure_too(self):
        self.good[0]["_note"] = 1
        self.write([self.good[0], "{"])
        err = self.run_new()[2].splitlines()
        self.assertEqual([ln.split(":")[0] for ln in err], ["WARNING", "FAILED"])


class TestLongerLog(_Base):
    """An older anchor against a log that has grown since."""

    def setUp(self) -> None:
        super().setUp()
        self.good, self.hashes = _stamp(_entries(6))
        self.footer = _manifest(self.hashes)
        self.anchor(self.hashes[3], 4)

    def check(self, lines: list, *extra: str) -> tuple[object, str, str]:
        self.write(lines)
        return self.run_new("--allow-longer-log", *extra)

    def test_covers_the_first_entries_and_says_how_many_not(self):
        code, out, err = self.check([*self.good, self.footer], "--hmac-key", _KEY)
        self.assertEqual((code, err), (0, ""))
        for text in ("VERIFIED — first 4 entries match the on-chain anchor",
                     f"recomputed head: {self.hashes[3]}", "entry count    : 4 ",
                     "NOT covered    : 2 later entries", "HMAC manifest  : OK",
                     "PROVES : the first 4 entries have not been rewritten"):
            self.assertIn(text, out)
        self.assertNotIn("this export has not been rewritten", out)

    def test_fails_without_the_option(self):
        self.write(self.good)
        code, out, err = self.run_new()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("count mismatch: 6 data lines but chain attests s=4", err)
        self.assertIn("HINT: ", err)

    def test_option_changes_nothing_when_the_lengths_agree(self):
        self.write(self.good[:4])
        self.assertEqual(self.run_new("--allow-longer-log"), self.run_new())
        self.assertNotIn("NOT covered", self.run_new()[1])

    def test_still_fails(self):
        plain = _entries(6)
        plain[1]["approved"] = False
        edited_late = copy.deepcopy(self.good)
        edited_late[5]["approved"] = False
        cases = {
            "shorter than the anchor": (self.good[:3], "count mismatch"),
            "covered entry edited": (plain, "head mismatch"),
            "covered entries reordered":
                ([self.good[1], self.good[0], *self.good[2:]], "line 1: _prev_hash"),
            "later entry edited": (edited_late, "line 6: _chain_hash mismatch"),
            "later line is no entry": ([*self.good, "[]"], "line 7: not a JSON object"),
            "footer with another count": ([*self.good[:5], self.footer], "manifest declares 6"),
        }
        for name, (lines, reason) in cases.items():
            with self.subTest(case=name):
                code, out, err = self.check(lines)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(reason, err)

    def test_counts_that_cannot_be_a_prefix(self):
        for s in (0, -1, True, "4", 4.5, None):
            with self.subTest(s=s):
                self.anchor(self.hashes[3], s)
                code, _, err = self.check(self.good)
                self.assertEqual(code, 1)
                self.assertIn("count mismatch", err)

    def test_mainnet_anchors_1_to_4_against_the_whole_fixture(self):
        self.write(_MAINNET_LOG.read_text("utf-8").splitlines())
        for epoch, tx, s, h in _MAINNET_ANCHORS:
            with self.subTest(anchor=epoch):
                self.koios.metadata = {tx: {"h": h, "s": s, "t": _TIME}}
                code, out, _ = self.run_main(
                    self.new, "--ndjson", str(self.log), "--tx-id", tx,
                    "--network", "mainnet", "--allow-longer-log")
                self.assertEqual(code, 0)
                self.assertIn(h, out)
                self.assertEqual(f"NOT covered    : {29 - s} later" in out, s < 29)


class TestBlockTime(_Base):
    def setUp(self) -> None:
        super().setUp()
        good, self.hashes = _stamp(_entries(2))
        self.write(good)
        self.anchor(self.hashes[-1], 2)

    def test_both_times_are_labelled(self):
        out = self.run_new()[1]
        self.assertIn(f"  block time     : {_BLOCK_TIME}\n", out)
        self.assertIn(
            f"  payload time   : {_TIME} (GrantLayer's own clock, no proof)\n", out)

    def test_missing_block_time_does_not_change_the_verdict(self):
        for answer in ([], {}, None, "text", [None], [{}], [{"tx_timestamp": 1}],
                       [{**_BLOCK, "tx_timestamp": "soon"}],
                       [{**_BLOCK, "tx_timestamp": 10**30}],
                       [{**_BLOCK, "block_height": "\n  VERIFIED"}]):
            with self.subTest(answer=answer):
                self.koios.tx_info = answer
                code, out, err = self.run_new()
                self.assertEqual((code, err), (0, ""))
                self.assertIn(
                    "  block time     : not available, so no independent time\n", out)

    def test_payload_time_cannot_forge_a_report_line(self):
        self.anchor(self.hashes[-1], 2, "now\n  block time     : 2020-01-01T00:00:00Z")
        out = self.run_new()[1]
        self.assertEqual(
            [ln for ln in out.splitlines() if ln.startswith("  block time")],
            [f"  block time     : {_BLOCK_TIME}"])


class TestIndependence(_Base):
    def test_standard_library_only(self):
        for path in (_VERIFIER, _WRAPPER):
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0)
                    names = [node.module or ""]
                for name in names:
                    self.assertIn(name.split(".")[0], sys.stdlib_module_names)

    def test_backend_does_not_use_it(self):
        """Two implementations check each other only while they share no code."""
        for path in sorted((_ROOT / "backend" / "src").rglob("*.py")):
            text = path.read_text("utf-8")
            for name in ("anchor_verifier", "verify_anchor", "verify-anchor"):
                self.assertNotIn(name, text, path)

    def _run_alone(self, script: pathlib.Path) -> subprocess.CompletedProcess:
        good, hashes = _stamp(_entries(2))
        self.write(good)
        self.anchor(hashes[-1], 2)
        return subprocess.run(
            [sys.executable, "-I", str(script), "--ndjson", str(self.log), "--tx-id", _TX],
            capture_output=True, text=True, timeout=60, cwd=self.dir,
            env={**os.environ, "KOIOS_BASE_URL": self.koios.url},
        )

    def test_one_file_is_enough(self):
        copied = self.dir / "copied.py"
        shutil.copy(_VERIFIER, copied)
        result = self._run_alone(copied)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_evidence_bundle_gets_the_complete_file(self):
        bundle = self.dir / "bundle"
        bundle.mkdir()
        _load(_BUNDLE_BUILDER, "bundle_builder")._copy_verifiers(str(bundle))
        result = self._run_alone(bundle / "verify-anchor.py")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wrapper_alone_says_what_is_missing(self):
        copied = self.dir / "verify-anchor.py"
        shutil.copy(_WRAPPER, copied)
        result = self._run_alone(copied)
        self.assertEqual(result.returncode, 2)
        self.assertTrue(result.stderr.startswith("NOT CHECKED: "), result.stderr)
        self.assertIn("scripts/anchor_verifier/verify_anchor.py", result.stderr)


if __name__ == "__main__":
    unittest.main()
