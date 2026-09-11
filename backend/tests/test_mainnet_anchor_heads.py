"""Mainnet anchor heads pinned to real chain data.

Four heads of the production audit chain were submitted to Cardano mainnet
under metadata label 923350. Those transactions are immutable: the payload
{h, s, t} for each is now a fixed public fact. This file pins the fold
against them.

The guard: fixtures/mainnet_anchor_chain_prefix.ndjson is the first 29
entries of the real `order=anchor` export for the anchored workspace,
verbatim. Folding the prefix up to each anchor's `s` MUST reproduce that
anchor's `h`. The export fold is a left fold from a genesis seed with no
window, over an append-only chain, so every prefix head is frozen for all
time — later appends cannot change it. If the canonical form, the field
set, the ordering, or the seed ever drifts, these heads stop reproducing
and this test fails.

29 entries is not an arbitrary cut: it is exactly the largest anchored `s`
of the four, so the fixture is the minimum prefix that covers all of them.

Three independent routes are checked, so a change that quietly fixes up one
of them still fails the others:
  1. recompute_head_from_records() over the prefix -> h
  2. the export line's own _chain_hash at position s -> h
  3. site/anchors.json publishes the same h

Route 3 is what stops the published site from drifting away from the code:
the values below are hardcoded from the on-chain transactions, not read
from anchors.json, so editing anchors.json alone cannot make this pass.
"""

from __future__ import annotations

import json
import pathlib
import unittest

_HERE = pathlib.Path(__file__).resolve()
_REPO_ROOT = _HERE.parents[2]
_FIXTURE = _HERE.parent / "fixtures" / "mainnet_anchor_chain_prefix.ndjson"
_SITE_ANCHORS = _REPO_ROOT / "site" / "anchors.json"

# The workspace whose chain was anchored. Recovered from the anchor_records
# bookkeeping table by tx_id — it is deliberately NOT on-chain (AnchorPayload
# carries exactly {h, s, t} and no workspace reference).
_ANCHORED_WORKSPACE_ID = "b0c6bcc2-15bd-459e-8819-4414da2dc1ae"

# Cardano mainnet metadata label for GrantLayer anchors.
_ANCHOR_LABEL = 923350

# (epoch, tx_id, s, h) — transcribed from the four confirmed mainnet
# transactions. These are immutable on-chain facts; if a value here ever
# needs editing, the fold has drifted and THAT is the bug.
_MAINNET_ANCHORS = [
    (
        1,
        "820b74da9a96072c055ac9f234cca88d1c6b0a29ec4a63270f78bff807e07c1a",
        7,
        "9c00b97663d46445b02058bb56bf8fd18997c30a457628be00061f3096d00969",
    ),
    (
        2,
        "f68e52376edbb7a07890e3579cd3e447d0a39a3a300d4ed2dc63f7aad29ba800",
        17,
        "33b609283f49aa0afee751bfce58529706a8b5f1d7108fa87de0569f096d53cc",
    ),
    (
        3,
        "45d344ebded8a439bcb2ad02cda30ce239754f73b407ec6b18cac3564e1a8ef4",
        25,
        "c8f6848db89a9e03785626cd4da24f92c68cd374f99aa621d924309622b4de7e",
    ),
    (
        4,
        "e451acb94c4c51cf4fc9d6ae2613fb810856cc594dba333f9d14f51ba3e0d16d",
        29,
        "5d9bf57e7bde0ac3003ae0d956ae8314c2a4363b75f8493ad445eaca537d1a64",
    ),
]

_MAX_ANCHORED_S = max(s for _epoch, _tx, s, _h in _MAINNET_ANCHORS)


def _load_prefix_records() -> list[dict]:
    """Load the fixture as export records.

    The fixture is data lines only — no manifest footer — so every line is
    an entry. A manifest line appearing here would silently shift every
    position after it, so it is rejected rather than skipped.
    """
    records = []
    with open(_FIXTURE, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if record.get("_type") == "manifest":
                raise AssertionError(
                    f"{_FIXTURE.name} line {lineno} is a manifest line; the "
                    "fixture must contain data lines only."
                )
            records.append(record)
    return records


class TestFixtureShape(unittest.TestCase):
    """The fixture must stay the exact prefix the anchors were folded over."""

    def setUp(self):
        self.records = _load_prefix_records()

    def test_fixture_covers_every_anchor(self):
        self.assertEqual(
            len(self.records),
            _MAX_ANCHORED_S,
            "fixture must hold exactly the largest anchored s entries",
        )

    def test_every_entry_belongs_to_the_anchored_workspace(self):
        for position, record in enumerate(self.records, 1):
            self.assertEqual(
                record.get("workspace_id"),
                _ANCHORED_WORKSPACE_ID,
                f"entry at position {position} is from a different workspace; "
                "the anchor export is single-workspace by construction",
            )

    def test_entries_are_in_ascending_seq_order(self):
        """seq ASC is the determinism guarantee the fold depends on."""
        seqs = [r.get("seq") for r in self.records]
        self.assertEqual(
            seqs,
            sorted(seqs),
            "fixture is not in ascending seq order; the anchor export orders "
            "by seq ASC and the fold is order-dependent",
        )


class TestMainnetAnchorHeads(unittest.TestCase):
    """Folding the prefix up to each anchored s must reproduce that anchor's h."""

    def setUp(self):
        self.records = _load_prefix_records()

    def test_fold_reproduces_each_anchored_head(self):
        from backend.src.api.routers.audit_compliance import (
            recompute_head_from_records,
        )

        for epoch, tx_id, s, h in _MAINNET_ANCHORS:
            with self.subTest(epoch=epoch, s=s):
                head = recompute_head_from_records(self.records[:s])
                self.assertEqual(
                    head["entry_count"],
                    s,
                    f"epoch {epoch}: folded entry_count does not match the "
                    f"anchored s",
                )
                self.assertEqual(
                    head["final_hash"],
                    h,
                    f"epoch {epoch}: the fold no longer reproduces the head "
                    f"anchored on mainnet in tx {tx_id}. The on-chain payload "
                    f"is immutable, so this means the fold drifted.",
                )

    def test_export_line_chain_hash_matches_each_anchored_head(self):
        """Second route: the running head the export itself recorded.

        Each export data line carries the _chain_hash it had at that
        position, so line s-1 is independently the head at s.
        """
        for epoch, tx_id, s, h in _MAINNET_ANCHORS:
            with self.subTest(epoch=epoch, s=s):
                self.assertEqual(
                    self.records[s - 1].get("_chain_hash"),
                    h,
                    f"epoch {epoch}: the exported _chain_hash at position {s} "
                    f"disagrees with the head anchored in tx {tx_id}",
                )

    def test_fold_is_prefix_stable(self):
        """Appending cannot change an already-anchored head.

        Folding the FULL fixture and folding each prefix must agree at every
        anchored position — that property is why a head anchored when the
        chain was 7 entries long still verifies now that it is thousands.
        """
        from backend.src.api.routers.audit_compliance import _iter_chain

        running = [entry_hash for _rec, _prev, entry_hash in _iter_chain(self.records)]
        for epoch, _tx_id, s, h in _MAINNET_ANCHORS:
            with self.subTest(epoch=epoch, s=s):
                self.assertEqual(
                    running[s - 1],
                    h,
                    f"epoch {epoch}: head at position {s} of the full fold "
                    f"differs from the anchored head — the fold is not "
                    f"prefix-stable",
                )


class TestSiteAnchorsJsonMatchesChain(unittest.TestCase):
    """The published site must not drift from the on-chain facts."""

    def setUp(self):
        with open(_SITE_ANCHORS, encoding="utf-8") as fh:
            self.site = json.load(fh)
        self.by_tx = {a["tx"]: a for a in self.site["anchors"]}

    def test_site_publishes_every_anchored_head(self):
        for epoch, tx_id, s, h in _MAINNET_ANCHORS:
            with self.subTest(epoch=epoch, tx=tx_id):
                self.assertIn(
                    tx_id,
                    self.by_tx,
                    f"site/anchors.json no longer publishes epoch {epoch} "
                    f"(tx {tx_id})",
                )
                published = self.by_tx[tx_id]
                self.assertEqual(
                    published["final_hash"],
                    h,
                    f"site/anchors.json publishes a final_hash for epoch "
                    f"{epoch} that is not the one anchored on mainnet",
                )
                self.assertEqual(
                    published["entry_count"],
                    s,
                    f"site/anchors.json publishes an entry_count for epoch "
                    f"{epoch} that is not the one anchored on mainnet",
                )

    def test_site_anchors_are_mainnet_under_the_expected_label(self):
        self.assertEqual(self.site["network"], "mainnet")
        self.assertEqual(self.site["metadata_label"], _ANCHOR_LABEL)
        for epoch, tx_id, _s, _h in _MAINNET_ANCHORS:
            with self.subTest(epoch=epoch):
                self.assertEqual(self.by_tx[tx_id]["network"], "mainnet")


if __name__ == "__main__":
    unittest.main()
