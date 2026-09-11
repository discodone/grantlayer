"""Runtime fold-parity pre-flight — the anchor job must refuse a diverged fold.

The anchored head is only worth anything if an auditor recomputing from the
PUBLIC export arrives at the same value. Two independent routes build the
entry dicts that get folded:

  * anchor : audit_compliance._load_workspace_entries — a hand-listed column
             set pushed through the ORM.
  * public : audit_compliance._load_workspace_entries_public_route —
             ``SELECT *`` pushed through the same _row_to_audit_event/to_dict
             normalisation the public export uses.

A drift between them (the class where the anchor path silently drops a column
the public export carries) produces a head that verifies against nothing. That
divergence has been caught in CI since the regression that introduced it — but
CI is not the deployed code. This module pins the check as a RUNTIME gate: it
runs on every anchor run, next to the empty-chain choke point, BEFORE any
transaction machinery exists.

The guard under proof:

  * Parity is recomputed live from the database on every run and compared to
    the head about to be anchored. A mismatch raises
    writer.AnchorFoldParityMismatch → job status "refused_fold_parity_mismatch".
  * Refusal happens BEFORE build_chain_context: no chain context, no probe, no
    balance read, no 'submitted' row, no tx. Never a silent skip — the refusal
    carries an operator-visible reason naming both heads.
  * A public-route read that itself fails is ALSO a refusal (same fail-closed
    posture as the balance guard): unable to prove parity ⇒ do not anchor.
  * On an honest chain the gate is transparent — the job proceeds and submits.

Data-level, not stubbed: a real SQLite chain is folded through both real
routes, so the tests cannot go vacuous. The divergence is injected by
monkeypatching ONE route, reproducing the real regression shape.

Self-provisions SQLite (listed in _sqlite_only_modules.py).
"""

from __future__ import annotations

import os

# pycardano 0.19.2 refuses to import without this; set before the first import.
os.environ.setdefault("CBOR_C_EXTENSION", "1")

import asyncio
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

_EXERCISE_PATCH = None


def setUpModule():
    """The job exercises the anchor-writer grant before the head gates; that
    seam has its own proofs (test_anchor_grant_exercise.py) and is stubbed to
    'allowed' here so this module pins only the parity gate."""
    global _EXERCISE_PATCH
    _EXERCISE_PATCH = mock.patch(
        "backend.src.workers.jobs._exercise_anchor_grant",
        return_value={"approved": True, "result": "allowed", "reasonCode": "access_granted"},
    )
    _EXERCISE_PATCH.start()


def tearDownModule():
    if _EXERCISE_PATCH is not None:
        _EXERCISE_PATCH.stop()


_WS = "44444444-4444-4444-4444-444444444444"
_TENANT = "t-parity-preflight"


def _cfg(**overrides):
    from backend.src.anchoring.config import CardanoConfig

    base = dict(
        enabled=True,
        blockfrost_project_id="preprodPID",
        signing_key='{"type":"x","cborHex":"00"}',
        workspace_id=_WS,
        network="preprod",
        max_wallet_lovelace=None,
        max_fee_lovelace=None,
        expected_address=None,
    )
    base.update(overrides)
    return CardanoConfig(**base)


def _make_db_maker():
    """Temp-file SQLite sessionmaker with all ORM tables created."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.src.core.orm import Base

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _seed_chain(maker, count=4):
    """Insert a real, seq-ordered workspace chain.

    Deliberately MIXED on reason_code (None on some rows, set on others): the
    omit-when-None field is exactly what the historical divergence dropped, so
    a chain that never exercises both sides of that branch could not detect it.
    """
    from backend.src.core.orm import AuditEvent

    with maker() as s:
        for i in range(1, count + 1):
            s.add(
                AuditEvent(
                    id=f"evt-{i:04d}",
                    timestamp=f"2026-07-18T0{i}:00:00.000000Z",
                    subject_id="anchor-writer",
                    role="agent",
                    action="submit_anchor",
                    resource="cardano/preprod",
                    approved=1,
                    reason="access granted",
                    matched_grant_id=None,
                    challenge_id=f"ch-{i}",
                    challenge_present=1,
                    challenge_result="passed",
                    grant_signature_result="valid",
                    row_hash=f"{i:064x}",
                    prev_hash=None if i == 1 else f"{i - 1:064x}",
                    tenant_id=_TENANT,
                    workspace_id=_WS,
                    scope="tenant",
                    seq=i,
                    reason_code=None if i % 2 else "access_granted",
                    constraint_violation=None,
                )
            )
        s.commit()


def _count_anchor_rows(maker):
    from backend.src.core.orm import AnchorRecord

    with maker() as s:
        return s.query(AnchorRecord).count()


def _run_job(maker, cfg=None, patches=()):
    """Run anchor_audit_chain with every network seam spied; return (result, spies).

    anchor_head is NOT stubbed — both folds run for real against the seeded
    chain, which is what keeps these tests data-level.
    """
    from backend.src.workers.jobs import anchor_audit_chain

    build_ctx = mock.MagicMock(name="build_chain_context",
                               return_value=mock.MagicMock(name="chain"))
    probe = mock.MagicMock(name="probe_reachable")
    submit = mock.MagicMock(name="submit_anchor", return_value="tx_parity_preflight")
    with ExitStack() as es:
        es.enter_context(mock.patch(
            "backend.src.anchoring.config.CardanoConfig.from_env",
            return_value=cfg or _cfg()))
        es.enter_context(mock.patch(
            "backend.src.anchoring.writer.build_chain_context", build_ctx))
        es.enter_context(mock.patch(
            "backend.src.anchoring.writer.probe_reachable", probe))
        es.enter_context(mock.patch(
            "backend.src.anchoring.writer.submit_anchor", submit))
        es.enter_context(mock.patch(
            "backend.src.core.db.get_session_maker", return_value=maker))
        for p in patches:
            es.enter_context(p)
        result = asyncio.run(anchor_audit_chain({}))
    return result, {"build_ctx": build_ctx, "probe": probe, "submit": submit}


def _drop_reason_code_from_anchor_route():
    """Reproduce the real regression: the ANCHOR route silently loses a column
    the public export still carries. Only one of the two routes is touched."""
    import backend.src.api.routers.audit_compliance as ac

    real = ac._load_workspace_entries

    def _regressed(session, workspace_id):
        entries = real(session, workspace_id)
        for e in entries:
            e.pop("reason_code", None)
        return entries

    return mock.patch.object(ac, "_load_workspace_entries", _regressed)


# =========================================================================== #
# The gate fires — diverged fold is refused before any tx machinery           #
# =========================================================================== #
class TestDivergedFoldIsRefused(unittest.TestCase):
    def test_diverged_fold_refused_nothing_built_or_submitted(self):
        maker = _make_db_maker()
        _seed_chain(maker)

        result, spies = _run_job(
            maker, patches=[_drop_reason_code_from_anchor_route()])

        self.assertEqual(result["status"], "refused_fold_parity_mismatch")
        self.assertIn("error", result)  # operator-visible reason, not a silent skip
        spies["build_ctx"].assert_not_called()  # refused BEFORE any tx machinery
        spies["probe"].assert_not_called()
        spies["submit"].assert_not_called()
        self.assertEqual(_count_anchor_rows(maker), 0)

    def test_refusal_names_both_heads(self):
        """The operator must be able to see WHICH two values disagreed."""
        maker = _make_db_maker()
        _seed_chain(maker)

        result, _ = _run_job(
            maker, patches=[_drop_reason_code_from_anchor_route()])

        self.assertIn("anchor", result["error"])
        self.assertIn("public", result["error"])

    def test_public_route_failure_is_also_a_refusal(self):
        """Unable to PROVE parity is not the same as parity — fail closed."""
        maker = _make_db_maker()
        _seed_chain(maker)

        boom = mock.patch(
            "backend.src.api.routers.audit_compliance.public_route_head",
            side_effect=RuntimeError("public route query failed"))
        result, spies = _run_job(maker, patches=[boom])

        self.assertEqual(result["status"], "refused_fold_parity_unavailable")
        spies["build_ctx"].assert_not_called()
        spies["submit"].assert_not_called()
        self.assertEqual(_count_anchor_rows(maker), 0)


# =========================================================================== #
# The gate is transparent on an honest chain                                  #
# =========================================================================== #
class TestHonestChainPassesTheGate(unittest.TestCase):
    def test_matching_folds_proceed_to_submit(self):
        maker = _make_db_maker()
        _seed_chain(maker)

        result, spies = _run_job(maker)

        self.assertEqual(result["status"], "confirmed")
        spies["submit"].assert_called_once()

    def test_both_routes_agree_on_the_seeded_chain(self):
        """Direct, job-free proof that the two routes fold identically — so the
        GREEN case above rides on real parity, not on the gate being a no-op."""
        from backend.src.api.routers.audit_compliance import (
            anchor_head,
            public_route_head,
        )

        maker = _make_db_maker()
        _seed_chain(maker)
        with maker() as s:
            a = anchor_head(s, _WS)
            p = public_route_head(s, _WS)

        self.assertEqual(a["final_hash"], p["final_hash"])
        self.assertEqual(a["entry_count"], p["entry_count"])
        self.assertEqual(a["entry_count"], 4)


# =========================================================================== #
# RED-before-GREEN: prove the detection depends on the gate                   #
# =========================================================================== #
class TestDetectionIsNonVacuous(unittest.TestCase):
    def test_without_the_gate_the_diverged_fold_would_be_submitted(self):
        """Neutralise assert_fold_parity and the SAME divergence sails through
        to submit — proving the refusal above rides on the real gate, not on
        some incidental failure elsewhere in the job."""
        maker = _make_db_maker()
        _seed_chain(maker)

        neutralised = mock.patch(
            "backend.src.anchoring.writer.assert_fold_parity", lambda *a, **k: None)
        result, spies = _run_job(
            maker, patches=[_drop_reason_code_from_anchor_route(), neutralised])

        self.assertEqual(result["status"], "confirmed")
        spies["submit"].assert_called_once()


if __name__ == "__main__":
    unittest.main()
