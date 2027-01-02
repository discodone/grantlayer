"""The homepage recomputes a published log in the visitor's browser.

The entries it ships must stay identical to the verbatim mainnet fixture, and
must fold to the anchor the page names. Otherwise the page would tell every
visitor that an intact log was changed.
"""
from __future__ import annotations

import json
import re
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
        english = f"{self.anchor['block']:,}"
        for page, block in (("index.html", english), ("de/index.html", english.replace(",", "."))):
            html = (_SITE / page).read_text()
            for value in (self.anchor["final_hash"], self.anchor["tx"], block):
                self.assertIn(value, html, page)

    def test_german_pages_mirror_the_english_ones(self):
        def shape(path):
            html = path.read_text()
            links = re.findall(r'href="(https://(?!grantlayer\.de)[^"]+)"', html)
            return re.findall(r'\bid="([^"]+)"', html), links, re.findall(r"<(h[1-3]|li|dt|section)\b", html)

        german = {"imprint": "impressum", "privacy": "datenschutz"}
        for folder in ("", "verify", "docs", "imprint", "privacy"):
            english_page = _SITE / folder / "index.html"
            german_page = _SITE / "de" / german.get(folder, folder) / "index.html"
            self.assertEqual(shape(english_page), shape(german_page), folder)
            self.assertIn('<html lang="de">', german_page.read_text())

    def test_every_page_links_to_imprint_and_privacy(self):
        for page in _SITE.rglob("*.html"):
            german = page.relative_to(_SITE).parts[0] == "de"
            for name in ("impressum/", "datenschutz/") if german else ("imprint/", "privacy/"):
                self.assertIn(name + '">', page.read_text(), str(page))

    def test_legal_pages_are_filled_in(self):
        """Blocks a merge while the address is still a placeholder."""
        open_fields = {
            f"{page.relative_to(_SITE)}: {field}"
            for page in _SITE.rglob("*.html")
            for field in re.findall(r"\[\[[A-Z]+\]\]", page.read_text())
        }
        self.assertEqual(open_fields, set())

    def test_pages_load_nothing_from_other_sites(self):
        for page in _SITE.rglob("*.html"):
            html = page.read_text()
            for marker in ("fonts.googleapis.com", "fonts.gstatic.com", 'src="http'):
                self.assertNotIn(marker, html, str(page))


if __name__ == "__main__":
    unittest.main()
