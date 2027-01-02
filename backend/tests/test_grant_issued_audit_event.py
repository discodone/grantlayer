"""Every grant that comes into or goes out of force names who did it.

* POST /v1/grants wrote one event about the grantee; the issuer was missing.
* Approving a request created a grant, revoking it removed one, but the chain
  only mentioned the request, never the grant id.

The event about the grantee keeps its exact content: ``subject_id`` there means
"who received the grant", and consumers read it that way. The issuer gets its
own ``grant_issued`` event, built like grant_renewed and grant_revoked.

Self-provisions SQLite (listed in _sqlite_only_modules.py).
"""

import asyncio
from unittest import mock

import backend.src.core.db as _db
from backend.src.core.models import Grant, GrantRequest
from backend.tests._admin_audit_base import TENANT, AdminAuditBase, failing_append

_UNTIL = "2099-01-01T00:00:00Z"
_APPEND = "backend.src.audit.audit_log.append_event"


def _grant_fields(**extra) -> dict:
    return dict(
        subject_id="agent-1",
        role="agent",
        action="deploy",
        resource="svc/issue",
        valid_from="2026-01-01T00:00:00Z",
        valid_until=_UNTIL,
        reason="issue test",
        **extra,
    )


class _GrantBase(AdminAuditBase):
    def assert_issued(self, grant_id: str, issuer: str) -> dict:
        event = self.one_event("grant_issued")
        self.assertEqual(event["subject_id"], issuer)
        self.assertEqual(event["role"], "operator")
        self.assertEqual(event["resource"], f"grant/{grant_id}")
        self.assertEqual(event["matched_grant_id"], grant_id)
        self.assertEqual(event["tenant_id"], TENANT)
        self.assertEqual(event["scope"], "tenant")
        self.assertEqual(
            event["reason"], f"grant_issued: to agent-1, validUntil {_UNTIL}"
        )
        self.assert_chain_valid()
        return event


class _DirectIssueBase(_GrantBase):
    def _post(self, headers):
        return self.client.post(
            "/v1/grants",
            json={
                "subjectId": "agent-1",
                "role": "agent",
                "action": "deploy",
                "resource": "svc/issue",
                "validFrom": "2026-01-01T00:00:00Z",
                "validUntil": _UNTIL,
                "createdBy": "claimed-by-the-client",
                "reason": "issue test",
            },
            headers=headers,
        )


class TestDirectIssue(_DirectIssueBase):
    def test_names_the_authenticated_issuer(self):
        resp = self._post(self.jwt("alice"))
        self.assertEqual(resp.status_code, 201, resp.text)
        issued = self.assert_issued(resp.json()["id"], "alice")
        self.assertEqual(issued["workspace_id"], self.one_event("deploy")["workspace_id"])

    def test_grantee_event_is_unchanged(self):
        self._post(self.jwt("alice"))
        event = self.one_event("deploy")
        self.assertEqual(event["subject_id"], "agent-1")
        self.assertEqual(event["role"], "agent")
        self.assertEqual(event["resource"], "svc/issue")
        self.assertEqual(event["reason"], "grant_created: issue test")

    def test_caller_without_identity_is_refused(self):
        resp = self._post(self.jwt_without_sub())
        self.assertGreaterEqual(resp.status_code, 400)
        self.assertEqual(self.rows("SELECT id FROM grants"), [])

    def test_audit_failure_rolls_the_grant_back(self):
        from backend.src.audit import audit_log

        real = audit_log.append_event

        def fail_on_issue(event, conn=None):
            if event.action == "grant_issued":
                failing_append()
            real(event, conn=conn)

        with mock.patch(_APPEND, fail_on_issue):
            resp = self._post(self.jwt("alice"))
        self.assertEqual(resp.status_code, 500, resp.text)
        self.assertEqual(self.rows("SELECT id FROM grants"), [])
        self.assertEqual(self.rows("SELECT id FROM audit_events"), [])

    def test_sync_service(self):
        from sqlalchemy.orm import Session

        from backend.src.core.repositories_sqlalchemy import SqlAlchemyGrantRepository
        from backend.src.grants.grant_service import GrantService

        with Session(_db.get_engine()) as session:
            grant = GrantService(
                SqlAlchemyGrantRepository(session), session
            ).create_grant(
                Grant(created_by="x", **_grant_fields()),
                TENANT,
                "ws-1",
                issued_by="alice",
            )
            session.commit()
        self.assert_issued(grant.id, "alice")


class TestStaticTokenIssue(_DirectIssueBase):
    """Legacy mode: the static admin token has no identity, so "admin" issued it."""

    env: dict[str, str] = {}

    def test_names_admin(self):
        resp = self._post({})
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assert_issued(resp.json()["id"], "admin")


class TestIssueAndRevokeThroughARequest(_GrantBase):
    """All three implementations of the request flow: API, sync service, module."""

    operator_model = True

    def _request(self) -> str:
        from backend.src.grants.grant_requests import create_grant_request

        return create_grant_request(
            GrantRequest(requested_by="requester", **_grant_fields()), tenant_id=TENANT
        ).id

    def _grant_id(self) -> str:
        return self.rows("SELECT id FROM grants")[0]["id"]

    def _workspace_id(self) -> str:
        return self.rows("SELECT workspace_id FROM grant_requests")[0]["workspace_id"]

    def _assert_revoked(self, revoker: str) -> None:
        event = self.one_event("grant_revoked")
        self.assertEqual(event["subject_id"], revoker)
        self.assertEqual(event["resource"], f"grant/{self._grant_id()}")
        self.assertEqual(event["matched_grant_id"], self._grant_id())
        self.assertEqual(self.rows("SELECT revoked FROM grants"), [{"revoked": 1}])
        self.assert_chain_valid()

    def test_api(self):
        request_id = self._request()
        resp = self.client.post(
            f"/v1/grant-requests/{request_id}/approve", headers=self.jwt("alice")
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assert_issued(self._grant_id(), "alice")

    def test_async_service(self):
        """The service behind the API; no route exposes its revoke_request."""
        from backend.src.core import repositories_sqlalchemy as repos
        from backend.src.grants.grant_request_service import AsyncGrantRequestService

        request_id = self._request()
        workspace_id = self._workspace_id()

        async def call(method, *args):
            async with _db.get_async_session_maker()() as session:
                service = AsyncGrantRequestService(
                    repos.SqlAlchemyAsyncGrantRequestRepository(session),
                    repos.SqlAlchemyAsyncGrantRepository(session),
                    session,
                )
                await getattr(service, method)(request_id, *args, TENANT, workspace_id)
                await session.commit()

        asyncio.run(call("approve_request", "alice"))
        self.assert_issued(self._grant_id(), "alice")
        asyncio.run(call("revoke_request", "bob", "done"))
        self._assert_revoked("bob")

    def test_module_functions(self):
        from backend.src.grants import grant_requests

        request_id = self._request()
        grant_requests.approve_grant_request(request_id, "alice", tenant_id=TENANT)
        self.assert_issued(self._grant_id(), "alice")
        grant_requests.revoke_grant_request(request_id, "bob", "done", tenant_id=TENANT)
        self._assert_revoked("bob")

    def test_sync_service(self):
        from sqlalchemy.orm import Session

        from backend.src.core import repositories_sqlalchemy as repos
        from backend.src.grants.grant_request_service import GrantRequestService

        request_id = self._request()
        workspace_id = self._workspace_id()
        with Session(_db.get_engine()) as session:
            service = GrantRequestService(
                repos.SqlAlchemyGrantRequestRepository(session),
                repos.SqlAlchemyGrantRepository(session),
                session,
            )
            service.approve_request(request_id, "alice", TENANT, workspace_id)
            session.commit()
            self.assert_issued(self._grant_id(), "alice")
            service.revoke_request(request_id, "bob", "done", TENANT, workspace_id)
            session.commit()
        self._assert_revoked("bob")

    def test_grant_revoked_earlier_is_not_revoked_twice_in_the_chain(self):
        from backend.src.grants import grant_requests

        request_id = self._request()
        grant_requests.approve_grant_request(request_id, "alice", tenant_id=TENANT)
        resp = self.client.post(
            f"/v1/grants/{self._grant_id()}/revoke",
            json={"reason": "first"},
            headers=self.jwt("carol"),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        grant_requests.revoke_grant_request(request_id, "bob", "done", tenant_id=TENANT)
        self._assert_revoked("carol")
