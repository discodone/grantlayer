"""Shared fixture for the admin-mutation audit tests: app on a private SQLite file."""

import os
import tempfile
import unittest
from unittest import mock

import sqlalchemy as sa

import backend.src.core.config as _cfg
import backend.src.core.db as _db

JWT_SECRET = "test-secret-admin-mutation-audit"
ADMIN_TOKEN = "test-static-admin-token"
TENANT = "demo"


class AdminAuditBase(unittest.TestCase):
    """JWT mode by default; subclasses override ``env`` / ``operator_model``."""

    env: dict[str, str] = {"GRANTLAYER_JWT_SECRET": JWT_SECRET}
    operator_model = False

    _ENV_KEYS = (
        "GRANTLAYER_JWT_SECRET",
        "GRANTLAYER_JWT_PRIVATE_KEY",
        "GRANTLAYER_JWT_PUBLIC_KEY",
        "GRANTLAYER_ADMIN_TOKEN",
        "GRANTLAYER_REQUIRE_ADMIN_TOKEN",
    )

    def setUp(self):
        from fastapi.testclient import TestClient

        from backend.src.api.app import create_app

        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self._db_path = tmp.name
        self.addCleanup(os.unlink, self._db_path)

        env = mock.patch.dict(
            os.environ,
            {"GRANTLAYER_ALLOW_PLAINTEXT_PRIVATE_KEY_FILE": "true"},
        )
        env.start()
        self.addCleanup(env.stop)
        for key in self._ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(self.env)

        for target, values in (
            (_cfg, {
                "ENABLE_OPERATOR_MODEL": self.operator_model,
                "GRANTLAYER_ALLOW_PLAINTEXT_PRIVATE_KEY_FILE": True,
                "GRANTLAYER_BOOTSTRAP_OPERATOR_TOKEN": "",
            }),
            (_db, {"DB_PATH_OR_URL": self._db_path, "DB_PATH": self._db_path}),
        ):
            patcher = mock.patch.multiple(target, **values)
            patcher.start()
            self.addCleanup(patcher.stop)

        _db.init_db()
        self.client = TestClient(create_app(), raise_server_exceptions=False)

    # ── callers ────────────────────────────────────────────────
    def jwt(self, sub="alice", role="owner", tenant_id=TENANT) -> dict:
        from backend.src.api.auth_jwt import create_dev_token

        token = create_dev_token(
            secret=JWT_SECRET, sub=sub, role=role, tenant_id=tenant_id
        )
        return {"Authorization": f"Bearer {token}"}

    def jwt_without_sub(self) -> dict:
        from backend.src.api.auth_jwt import encode_token

        claims = {"role": "owner", "tenant_id": TENANT}
        if _cfg.JWT_ISSUER:
            claims["iss"] = _cfg.JWT_ISSUER
        if _cfg.JWT_AUDIENCE:
            claims["aud"] = _cfg.JWT_AUDIENCE
        return {"Authorization": f"Bearer {encode_token(claims, JWT_SECRET)}"}

    # ── database ───────────────────────────────────────────────
    def rows(self, sql: str, **params) -> list[dict]:
        engine = sa.create_engine(f"sqlite:///{self._db_path}")
        try:
            with engine.connect() as conn:
                return [dict(r) for r in conn.execute(sa.text(sql), params).mappings()]
        finally:
            engine.dispose()

    def write(self, sql: str, **params) -> None:
        engine = sa.create_engine(f"sqlite:///{self._db_path}")
        try:
            with engine.begin() as conn:
                conn.execute(sa.text(sql), params)
        finally:
            engine.dispose()

    def events(self, action: str) -> list[dict]:
        return self.rows(
            "SELECT * FROM audit_events WHERE action = :a ORDER BY seq", a=action
        )

    def one_event(self, action: str) -> dict:
        found = self.events(action)
        self.assertEqual(len(found), 1, f"expected exactly one {action!r} event")
        return found[0]

    def assert_chain_valid(self) -> None:
        from backend.src.audit.audit_log import verify_audit_hash_chain

        report = verify_audit_hash_chain()
        self.assertTrue(report["valid"], report["failures"])


def failing_append(*_args, **_kwargs):
    raise RuntimeError("simulated audit-store failure")
