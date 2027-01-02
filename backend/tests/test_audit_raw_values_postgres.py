"""Direct edits to an equivalent raw audit value, on real PostgreSQL.

The SQLite cases live in test_tamper_evidence_adversarial.py. PostgreSQL types
its columns, so only out-of-range integers and empty strings are possible here.
"""

import uuid

import pytest
from sqlalchemy import text

import backend.src.audit.audit_log as audit
import backend.src.core.db as db
from backend.src.core.models import AuditEvent

pytestmark = pytest.mark.skipif(
    db.DB_BACKEND != "postgres", reason="needs a real PostgreSQL database"
)


@pytest.fixture
def event_ids():
    ids = [str(uuid.uuid4()) for _ in range(3)]
    for event_id in ids:
        audit.append_event(AuditEvent(
            id=event_id, subject_id="s", role="agent", action="a", resource="r",
            approved=True, reason="ok", challenge_present=True,
            tenant_id="demo", workspace_id="default", scope="tenant",
        ))
    result = audit.verify_audit_hash_chain()
    assert result["valid"] and result["checked"] == 3, result
    return ids


def _edit(event_id, assignment):
    """Change a row the way a database owner can: with the triggers off."""
    with db.get_engine().begin() as conn:
        conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
        conn.execute(
            text(f"UPDATE audit_events SET {assignment} WHERE id = :id"),
            {"id": event_id},
        )
        conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))


@pytest.mark.parametrize("assignment", [
    "approved = 9",
    "challenge_present = 9",
    "challenge_result = ''",
    "grant_signature_result = ''",
])
def test_equivalent_raw_value_is_rejected(event_ids, assignment):
    _edit(event_ids[1], assignment)
    result = audit.verify_audit_hash_chain()
    assert not result["valid"]
    assert [f["event_id"] for f in result["failures"]] == [event_ids[1]]
    assert "non-canonical stored value" in result["failures"][0]["reason"]


def test_legacy_null_values_stay_valid(event_ids):
    legacy = AuditEvent(
        subject_id="s", role="agent", action="a", resource="r", approved=True,
        reason="ok", tenant_id="demo", workspace_id="default", scope="tenant",
    )
    audit.append_event(legacy)
    _edit(
        legacy.id,
        "challenge_present = NULL, challenge_result = NULL, "
        "grant_signature_result = NULL",
    )
    result = audit.verify_audit_hash_chain()
    assert result["valid"], result["failures"]
    assert result["checked"] == 4
