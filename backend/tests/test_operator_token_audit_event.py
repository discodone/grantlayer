"""Rotating an operator token and bootstrapping an operator must be witnessed.

rotate_operator_token() and both service variants replaced the credential of an
operator without an audit event, and the bootstrap operator (role "owner" by
default) appeared in the operators table with no trace in the chain.

Self-provisions SQLite (listed in _sqlite_only_modules.py).
"""

import asyncio
from unittest import mock

import backend.src.core.config as _cfg
import backend.src.core.db as _db
from backend.src.auth import operators
from backend.src.core.models import SYSTEM_WORKSPACE
from backend.tests._admin_audit_base import TENANT, AdminAuditBase, failing_append

_APPEND = "backend.src.audit.audit_log.append_event"


class TestOperatorTokenRotationAuditEvent(AdminAuditBase):
    def setUp(self):
        super().setUp()
        self.operator, self.old_token = operators.create_operator(
            "Op", "owner", "raw-token-before-rotation", TENANT
        )
        self.op_id = self.operator.operator_id

    def _secrets(self) -> dict:
        return self.rows(
            "SELECT token_hash, token_lookup_hash FROM operators WHERE id=:i",
            i=self.op_id,
        )[0]

    def _assert_witnessed(self, new_token: str) -> None:
        event = self.one_event("operator_token_rotated")
        self.assertEqual(event["subject_id"], "alice")
        self.assertEqual(event["resource"], f"operator/{self.op_id}")
        self.assertEqual(event["tenant_id"], TENANT)
        self.assertEqual(event["workspace_id"], SYSTEM_WORKSPACE)
        self.assertEqual(event["scope"], "tenant_admin")
        for secret in (self.old_token, new_token, *self._secrets().values()):
            self.assertNotIn(secret, str(event))
        self.assert_chain_valid()

    def test_module_function(self):
        token = operators.rotate_operator_token(self.op_id, rotated_by="alice")
        self._assert_witnessed(token)

    def test_module_function_uses_the_callers_session(self):
        from sqlalchemy.orm import Session

        with Session(_db.get_engine()) as session:
            operators.rotate_operator_token(
                self.op_id, rotated_by="alice", session=session
            )
            session.rollback()
        self.assertEqual(self.events("operator_token_rotated"), [])

    def test_sync_service(self):
        from sqlalchemy.orm import Session

        from backend.src.auth.operator_service import OperatorService
        from backend.src.core.repositories_sqlalchemy import (
            SqlAlchemyOperatorRepository,
        )

        with Session(_db.get_engine()) as session:
            service = OperatorService(SqlAlchemyOperatorRepository(session), session)
            token = service.rotate_token(self.op_id, rotated_by="alice")
            session.commit()
        self._assert_witnessed(token)

    def test_async_service(self):
        from backend.src.auth.operator_service import AsyncOperatorService
        from backend.src.core.repositories_sqlalchemy import (
            SqlAlchemyAsyncOperatorRepository,
        )

        async def rotate():
            async with _db.get_async_session_maker()() as session:
                service = AsyncOperatorService(
                    SqlAlchemyAsyncOperatorRepository(session), session
                )
                token = await service.rotate_token(self.op_id, rotated_by="alice")
                await session.commit()
                return token

        self._assert_witnessed(asyncio.run(rotate()))

    def test_audit_failure_keeps_the_old_token(self):
        before = self._secrets()
        with mock.patch(_APPEND, failing_append), self.assertRaises(RuntimeError):
            operators.rotate_operator_token(self.op_id, rotated_by="alice")
        self.assertEqual(self._secrets(), before)

    def test_unknown_operator_writes_no_event(self):
        self.assertIsNone(
            operators.rotate_operator_token("missing", rotated_by="alice")
        )
        self.assertEqual(self.events("operator_token_rotated"), [])

    def test_actor_is_mandatory(self):
        with self.assertRaises(TypeError):
            operators.rotate_operator_token(self.op_id)


class TestBootstrapOperatorAuditEvent(AdminAuditBase):
    def _bootstrap(self):
        with mock.patch.multiple(
            _cfg,
            ENABLE_OPERATOR_MODEL=True,
            GRANTLAYER_BOOTSTRAP_OPERATOR_TOKEN="raw-bootstrap-token",
            GRANTLAYER_BOOTSTRAP_OPERATOR_ID="boot-op",
        ):
            operators.bootstrap_operator_if_needed()

    def test_witnessed_exactly_once(self):
        self._bootstrap()
        self._bootstrap()
        event = self.one_event("operator_created")
        self.assertEqual(event["subject_id"], "bootstrap")
        self.assertEqual(event["resource"], "operator/boot-op")
        self.assertNotIn("raw-bootstrap-token", str(event))
        self.assert_chain_valid()

    def test_audit_failure_creates_no_operator(self):
        with mock.patch(_APPEND, failing_append), self.assertRaises(RuntimeError):
            self._bootstrap()
        self.assertEqual(self.rows("SELECT id FROM operators"), [])
