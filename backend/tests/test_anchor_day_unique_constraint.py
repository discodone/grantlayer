"""UTC-day anchor idempotency, enforced by the database.

One anchor per (workspace, UTC day) was enforced only by an application-side
read-then-write: SELECT for an existing row, then INSERT. Two workers whose
reads interleave before either insert both pass that check and both submit —
two paid mainnet transactions witnessing the same day. A check that a race can
walk through is not idempotency; it is a narrow window.

This module pins the invariant where a race cannot get past it: a UNIQUE index
on (workspace_id, anchor_day) in the database itself.

Two design points the tests fix in place:

  * ``anchor_day`` is a STORED column, not a derived expression. The UTC day was
    only ever recoverable by string-prefixing ``anchored_at``, which is not an
    index key any portable dialect will build a unique constraint over.
  * The index is PARTIAL — ``WHERE status IN ('submitted', 'confirmed')`` —
    matching the exact predicate the application guard already used. A total
    UNIQUE would let one transient failed submit permanently block every retry
    for the rest of that UTC day, turning a recoverable network blip into a
    lost day of anchoring. A 'failed' row must never hold the slot.

The read-then-write path keeps its pre-check (it is the cheap common case) but
must now treat the IntegrityError as the same answer the pre-check gives —
"already anchored today" — and not as a crash.

Runs against SQLite always, and against PostgreSQL when
GRANTLAYER_TEST_DATABASE_URL / GRANTLAYER_DATABASE_URL points at one; the
partial-index semantics differ enough between the two that proving it on one
backend proves nothing about the other.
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

from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

_WS = "55555555-5555-5555-5555-555555555555"
_OTHER_WS = "66666666-6666-6666-6666-666666666666"
_DAY = "2026-07-18"
_OTHER_DAY = "2026-07-19"

# The five confirmed production rows, in their real shape: one workspace, five
# distinct UTC days, every row 'confirmed'. The migration must apply over this
# without conflict — that is the whole point of verifying against real data
# rather than an invented fixture.
_PRODUCTION_ROWS = [
    ("c09dd999ca4f46cea3e67490e6c246da", 7, "2026-07-18T16:08:33.066986+00:00"),
    ("73b127c3d95d402ca241e3894c5650d6", 17, "2026-07-19T06:21:46.686710+00:00"),
    ("66c2144e7d774beebe63582ac7af2268", 25, "2026-07-20T06:38:10.827691+00:00"),
    ("65dd6ad20aaf4b32a99cea31b701dc6d", 29, "2026-07-22T08:23:10.868163+00:00"),
    ("09a11f040b924dc785eaa4cf3ccc562a", 1338, "2026-07-27T04:49:00.948199+00:00"),
]


def _pg_url() -> str | None:
    url = os.environ.get("GRANTLAYER_TEST_DATABASE_URL") or os.environ.get(
        "GRANTLAYER_DATABASE_URL"
    )
    if not url or not url.startswith(("postgres://", "postgresql://")):
        return None
    return url.replace("postgres://", "postgresql://", 1)


def _sqlite_engine():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return create_engine(f"sqlite:///{path}")


def _row(rid, workspace_id, day, status="confirmed", entry_count=7, anchored_at=None):
    from backend.src.core.orm import AnchorRecord

    return AnchorRecord(
        id=rid,
        workspace_id=workspace_id,
        final_hash="a" * 64,
        entry_count=entry_count,
        anchored_at=anchored_at or f"{day}T06:00:00.000000+00:00",
        anchor_day=day,
        tx_id=None,
        network="mainnet",
        anchor_label=923350,
        status=status,
    )


class _ConstraintContract:
    """Backend-agnostic proofs. Subclasses supply a fresh engine."""

    def _maker(self):
        raise NotImplementedError

    def setUp(self):
        self.maker = self._maker()

    def test_two_confirmed_rows_same_workspace_and_day_are_rejected(self):
        with self.maker() as s:
            s.add(_row("r1", _WS, _DAY))
            s.commit()
        with self.assertRaises(IntegrityError):
            with self.maker() as s:
                s.add(_row("r2", _WS, _DAY))
                s.commit()

    def test_submitted_also_holds_the_slot(self):
        """'submitted' is in-flight, not free — it must block a second attempt
        exactly as 'confirmed' does, or a crash mid-submit reopens the day."""
        with self.maker() as s:
            s.add(_row("r1", _WS, _DAY, status="submitted"))
            s.commit()
        with self.assertRaises(IntegrityError):
            with self.maker() as s:
                s.add(_row("r2", _WS, _DAY, status="confirmed"))
                s.commit()

    def test_same_workspace_different_day_is_allowed(self):
        with self.maker() as s:
            s.add(_row("r1", _WS, _DAY))
            s.add(_row("r2", _WS, _OTHER_DAY))
            s.commit()
        with self.maker() as s:
            self.assertEqual(s.execute(
                text("SELECT COUNT(*) FROM anchor_records")).scalar(), 2)

    def test_different_workspace_same_day_is_allowed(self):
        with self.maker() as s:
            s.add(_row("r1", _WS, _DAY))
            s.add(_row("r2", _OTHER_WS, _DAY))
            s.commit()
        with self.maker() as s:
            self.assertEqual(s.execute(
                text("SELECT COUNT(*) FROM anchor_records")).scalar(), 2)

    def test_failed_rows_do_not_hold_the_slot(self):
        """A transient submit failure must not cost the rest of the UTC day.
        Many 'failed' rows coexist, and a later success still inserts."""
        with self.maker() as s:
            s.add(_row("f1", _WS, _DAY, status="failed"))
            s.add(_row("f2", _WS, _DAY, status="failed"))
            s.commit()
        with self.maker() as s:
            s.add(_row("ok", _WS, _DAY, status="confirmed"))
            s.commit()
        with self.maker() as s:
            self.assertEqual(s.execute(
                text("SELECT COUNT(*) FROM anchor_records")).scalar(), 3)

    def test_the_five_production_rows_apply_without_conflict(self):
        """The real production data, verbatim: one workspace, five distinct UTC
        days, all confirmed. If the constraint could not hold over these, the
        migration could not be deployed."""
        with self.maker() as s:
            for rid, count, anchored_at in _PRODUCTION_ROWS:
                s.add(_row(rid, "b0c6bcc2-15bd-459e-8819-4414da2dc1ae",
                           anchored_at[:10], entry_count=count,
                           anchored_at=anchored_at))
            s.commit()
        with self.maker() as s:
            self.assertEqual(s.execute(
                text("SELECT COUNT(*) FROM anchor_records")).scalar(), 5)
            self.assertEqual(s.execute(text(
                "SELECT COUNT(DISTINCT anchor_day) FROM anchor_records")).scalar(), 5)


class TestConstraintSqlite(_ConstraintContract, unittest.TestCase):
    def _maker(self):
        from backend.src.core.orm import Base

        engine = _sqlite_engine()
        Base.metadata.create_all(engine)
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@unittest.skipIf(_pg_url() is None, "no PostgreSQL URL configured")
class TestConstraintPostgres(_ConstraintContract, unittest.TestCase):
    def _maker(self):
        from backend.src.core.orm import AnchorRecord, Base

        engine = create_engine(_pg_url())
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS anchor_records CASCADE"))
        AnchorRecord.__table__.create(engine)
        self.addCleanup(lambda: Base.metadata.bind if False else None)
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)


# =========================================================================== #
# Migration: applies over the real production rows, on both backends          #
# =========================================================================== #
class _MigrationContract:
    """The migration must add the column, backfill the UTC day from
    anchored_at, and build the partial unique index — over pre-existing rows
    that were written before the column existed."""

    def _engine(self):
        raise NotImplementedError

    def _pre_migration_table(self, conn):
        """anchor_records as it existed BEFORE this migration: 9 columns, no
        anchor_day."""
        conn.execute(text("DROP TABLE IF EXISTS anchor_records"))
        conn.execute(text(
            "CREATE TABLE anchor_records ("
            " id TEXT PRIMARY KEY,"
            " workspace_id TEXT NOT NULL,"
            " final_hash TEXT NOT NULL,"
            " entry_count INTEGER NOT NULL,"
            " anchored_at TEXT NOT NULL,"
            " tx_id TEXT,"
            " network TEXT NOT NULL,"
            " anchor_label INTEGER NOT NULL,"
            " status TEXT NOT NULL)"
        ))
        for rid, count, anchored_at in _PRODUCTION_ROWS:
            conn.execute(
                text(
                    "INSERT INTO anchor_records (id, workspace_id, final_hash,"
                    " entry_count, anchored_at, tx_id, network, anchor_label, status)"
                    " VALUES (:id, :ws, :h, :c, :at, NULL, 'mainnet', 923350,"
                    " 'confirmed')"
                ),
                {"id": rid, "ws": "b0c6bcc2-15bd-459e-8819-4414da2dc1ae",
                 "h": "a" * 64, "c": count, "at": anchored_at},
            )

    def test_migration_backfills_and_constrains_the_five_rows(self):
        from backend.migrations_alembic.versions.e1f2a3b4c5d6_anchor_records_utc_day_unique import (  # noqa: E501
            _apply,
        )

        engine = self._engine()
        with engine.begin() as conn:
            self._pre_migration_table(conn)
            _apply(conn)

        with engine.begin() as conn:
            days = [r[0] for r in conn.execute(text(
                "SELECT anchor_day FROM anchor_records ORDER BY anchored_at"))]
        self.assertEqual(
            days,
            ["2026-07-18", "2026-07-19", "2026-07-20", "2026-07-22", "2026-07-27"],
            "anchor_day must be backfilled as the UTC day of anchored_at",
        )

        # And the constraint is live afterwards.
        with self.assertRaises(Exception):
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO anchor_records (id, workspace_id, final_hash,"
                    " entry_count, anchored_at, anchor_day, tx_id, network,"
                    " anchor_label, status) VALUES ('dup',"
                    " 'b0c6bcc2-15bd-459e-8819-4414da2dc1ae', :h, 7,"
                    " '2026-07-18T20:00:00+00:00', '2026-07-18', NULL,"
                    " 'mainnet', 923350, 'confirmed')"), {"h": "a" * 64})

    def test_migration_is_idempotent(self):
        from backend.migrations_alembic.versions.e1f2a3b4c5d6_anchor_records_utc_day_unique import (  # noqa: E501
            _apply,
        )

        engine = self._engine()
        with engine.begin() as conn:
            self._pre_migration_table(conn)
            _apply(conn)
            _apply(conn)  # second run must be a clean no-op
        with engine.begin() as conn:
            self.assertEqual(conn.execute(text(
                "SELECT COUNT(*) FROM anchor_records")).scalar(), 5)


class TestMigrationSqlite(_MigrationContract, unittest.TestCase):
    def _engine(self):
        return _sqlite_engine()


@unittest.skipIf(_pg_url() is None, "no PostgreSQL URL configured")
class TestMigrationPostgres(_MigrationContract, unittest.TestCase):
    def _engine(self):
        return create_engine(_pg_url())


# =========================================================================== #
# The job handles the race as an answer, not as a crash                       #
# =========================================================================== #
class TestJobHandlesTheRace(unittest.TestCase):
    """The pre-check stays (cheap common case), but when two runs interleave the
    loser must read the IntegrityError as 'already anchored today'."""

    def _maker(self):
        from backend.src.core.orm import Base

        engine = _sqlite_engine()
        Base.metadata.create_all(engine)
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def _cfg(self):
        from backend.src.anchoring.config import CardanoConfig

        return CardanoConfig(
            enabled=True, blockfrost_project_id="preprodPID",
            signing_key='{"type":"x","cborHex":"00"}', workspace_id=_WS,
            network="preprod", max_wallet_lovelace=None, max_fee_lovelace=None,
            expected_address=None,
        )

    def test_losing_the_race_is_skipped_not_crashed(self):
        from backend.src.workers.jobs import anchor_audit_chain

        maker = self._maker()
        head = {"final_hash": "b" * 64, "entry_count": 5}
        submit = mock.MagicMock(name="submit_anchor", return_value="tx_race")

        # The winner's row lands AFTER this run's pre-check and BEFORE its
        # insert — exactly the interleaving the pre-check cannot see.
        def _slip_in(*_a, **_k):
            from datetime import datetime, timezone
            today = datetime.now(timezone.utc).date().isoformat()
            with maker() as s:
                s.add(_row("winner", _WS, today, status="confirmed"))
                s.commit()
            return dict(head)

        with ExitStack() as es:
            es.enter_context(mock.patch(
                "backend.src.anchoring.config.CardanoConfig.from_env",
                return_value=self._cfg()))
            es.enter_context(mock.patch(
                "backend.src.workers.jobs._exercise_anchor_grant",
                return_value={"approved": True, "result": "allowed",
                              "reasonCode": "access_granted"}))
            es.enter_context(mock.patch(
                "backend.src.api.routers.audit_compliance.anchor_head",
                side_effect=_slip_in))
            es.enter_context(mock.patch(
                "backend.src.api.routers.audit_compliance.public_route_head",
                return_value=dict(head)))
            es.enter_context(mock.patch(
                "backend.src.anchoring.writer.build_chain_context",
                return_value=mock.MagicMock(name="chain")))
            es.enter_context(mock.patch(
                "backend.src.anchoring.writer.probe_reachable", mock.MagicMock()))
            es.enter_context(mock.patch(
                "backend.src.anchoring.writer.submit_anchor", submit))
            es.enter_context(mock.patch(
                "backend.src.core.db.get_session_maker", return_value=maker))
            result = asyncio.run(anchor_audit_chain({}))

        self.assertEqual(result["status"], "skipped_already_anchored_today")
        submit.assert_not_called()  # the loser must NOT pay for a second tx
        with maker() as s:
            self.assertEqual(s.execute(text(
                "SELECT COUNT(*) FROM anchor_records")).scalar(), 1)


if __name__ == "__main__":
    unittest.main()
