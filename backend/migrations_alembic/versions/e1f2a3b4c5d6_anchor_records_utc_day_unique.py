"""anchor_records: one anchor per (workspace, UTC day), enforced by the database

Revision ID: e1f2a3b4c5d6
Revises: c9d0e1f2a3b4
Create Date: 2026-09-11

The daily anchor job enforced idempotency with a read-then-write: SELECT for an
existing row for today, then INSERT. Two workers whose reads interleave before
either insert both pass and both submit — two paid mainnet transactions
witnessing the same UTC day. This moves the invariant into the database, where
a race cannot walk through it.

Adds:
  - anchor_records.anchor_day, backfilled as the UTC day of anchored_at. A
    stored column, not a derived expression: anchored_at is an ISO-8601 TEXT
    column and no portable dialect will build a unique constraint over a
    string-prefix of it.
  - uq_anchor_records_workspace_day: UNIQUE (workspace_id, anchor_day),
    PARTIAL on status IN ('submitted', 'confirmed').

The index is partial on purpose, mirroring the predicate the application guard
already used. A total UNIQUE would let one transient 'failed' submit
permanently hold the slot and block every retry for the rest of that UTC day,
turning a recoverable network blip into a lost day of anchoring.

Additive and idempotent: no row is rewritten beyond the backfill of a column
that did not previously exist, nothing about the audit chain, the export fold
or any anchored head is touched. Verified against the five confirmed production
rows (one workspace, five distinct UTC days) — see
backend/tests/test_anchor_day_unique_constraint.py, which applies this
migration over those exact rows on both SQLite and PostgreSQL.
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, Sequence[str], None] = "c9d0e1f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "anchor_records"
_COLUMN = "anchor_day"
_INDEX = "uq_anchor_records_workspace_day"
_PREDICATE = "status IN ('submitted', 'confirmed')"


def _has_column(conn, table: str, column: str) -> bool:
    if conn.dialect.name == "postgresql":
        return conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).fetchone() is not None
    rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
    return any(r[1] == column for r in rows)


def _apply(conn) -> None:
    """Add the column, backfill it, and build the partial unique index.

    Split out from upgrade() so the tests can drive it against a throwaway
    engine on both backends without standing up Alembic. Every step is
    existence-guarded, so a second run is a clean no-op.
    """
    if not _has_column(conn, _TABLE, _COLUMN):
        conn.execute(text(f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} TEXT"))

    # Backfill: the UTC day is the first 10 characters of the ISO-8601
    # anchored_at ("2026-07-18T16:08:33.066986+00:00" -> "2026-07-18"). Every
    # value the job has ever written is UTC by construction (datetime.now(
    # timezone.utc)), so the prefix is the day with no conversion needed.
    conn.execute(
        text(
            f"UPDATE {_TABLE} SET {_COLUMN} = substr(anchored_at, 1, 10) "
            f"WHERE {_COLUMN} IS NULL"
        )
    )

    # Partial unique index — same predicate as the application guard, so a
    # 'failed' row never holds the slot. Supported by PostgreSQL and by SQLite
    # (partial indexes since 3.8.0).
    conn.execute(
        text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX} "
            f"ON {_TABLE} (workspace_id, {_COLUMN}) WHERE {_PREDICATE}"
        )
    )


def upgrade() -> None:
    _apply(op.get_bind())


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text(f"DROP INDEX IF EXISTS {_INDEX}"))
    if _has_column(conn, _TABLE, _COLUMN):
        if conn.dialect.name == "postgresql":
            conn.execute(text(f"ALTER TABLE {_TABLE} DROP COLUMN {_COLUMN}"))
        else:
            with op.batch_alter_table(_TABLE) as batch:
                batch.drop_column(_COLUMN)
