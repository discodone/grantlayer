"""The homepage recomputes a published log in the visitor's browser.

The entries it ships must stay identical to the verbatim mainnet fixture, and
must fold to the anchor the page names. Otherwise the page would tell every
visitor that an intact log was changed.
"""
from __future__ import annotations

import json
import runpy
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SITE = _ROOT / "site"


class TestHomepageLog(unittest.TestCase):
    def setUp(self):
        self.lines = (_SITE / "first-entries.ndjson").read_text().splitlines()
        self.anchor = json.loads((_SITE / "anchors.json").read_text())["anchors"][0]

    def test_entries_are_the_verbatim_mainnet_prefix(self):
        fixture = _ROOT / "backend/tests/fixtures/mainnet_anchor_chain_prefix.ndjson"
        self.assertEqual(self.lines, fixture.read_text().splitlines()[: len(self.lines)])

    def test_entries_fold_to_the_first_anchor(self):
        verifier = runpy.run_path(str(_ROOT / "scripts/verify-anchor.py"))
        result = verifier["recompute_head"]([json.loads(line) for line in self.lines])
        self.assertEqual(result["final_hash"], self.anchor["final_hash"])
        self.assertEqual(result["entry_count"], self.anchor["entry_count"])

    def test_homepage_names_the_first_anchor(self):
        html = (_SITE / "index.html").read_text()
        self.assertIn(self.anchor["final_hash"], html)
        self.assertIn(f"{self.anchor['block']:,}", html)
        self.assertIn(self.anchor["tx"], html)

    def test_pages_load_nothing_from_other_sites(self):
        for page in _SITE.rglob("*.html"):
            html = page.read_text()
            for marker in ("fonts.googleapis.com", "fonts.gstatic.com", 'src="http'):
                self.assertNotIn(marker, html, page.name)


if __name__ == "__main__":
    unittest.main()
