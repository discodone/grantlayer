"""Admin events must name the caller, not a fixed placeholder.

operator_created / operator_revoked recorded the literal subject "admin" for
every caller, and the bulk endpoints recorded "bulk" in operator-model mode
(where the identity is under ``operator.operatorId``, not ``sub``). The chain
then proves that something happened but not who did it.

"admin" stays correct for the static admin token: it carries no identity.

Self-provisions SQLite (listed in _sqlite_only_modules.py).
"""

from backend.tests._admin_audit_base import ADMIN_TOKEN, TENANT, AdminAuditBase


class TestOperatorEventsNameTheJwtCaller(AdminAuditBase):
    def _create(self, headers):
        return self.client.post(
            "/v1/admin/operators",
            json={"name": "New Op", "role": "auditor", "tenantId": TENANT},
            headers=headers,
        )

    def test_create_names_the_caller(self):
        resp = self._create(self.jwt("alice"))
        self.assertEqual(resp.status_code, 201, resp.text)
        event = self.one_event("operator_created")
        self.assertEqual(event["subject_id"], "alice")
        self.assertEqual(event["resource"], f"operator/{resp.json()['operatorId']}")
        self.assertNotIn(resp.json()["token"], str(event))

    def test_revoke_names_the_caller(self):
        op_id = self._create(self.jwt("alice")).json()["operatorId"]
        resp = self.client.post(
            f"/v1/admin/operators/{op_id}/revoke", headers=self.jwt("bob")
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.one_event("operator_revoked")["subject_id"], "bob")
        self.assert_chain_valid()

    def test_caller_without_identity_is_refused_before_any_write(self):
        resp = self._create(self.jwt_without_sub())
        self.assertEqual(resp.status_code, 500, resp.text)
        self.assertEqual(
            resp.json()["detail"]["errorCode"], "operator_identity_unresolved"
        )
        self.assertEqual(self.rows("SELECT id FROM operators"), [])
        self.assertEqual(self.events("operator_created"), [])


class TestStaticAdminTokenStaysAdmin(AdminAuditBase):
    env = {
        "GRANTLAYER_ADMIN_TOKEN": ADMIN_TOKEN,
        "GRANTLAYER_REQUIRE_ADMIN_TOKEN": "true",
    }
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    def test_operator_create(self):
        resp = self.client.post(
            "/v1/admin/operators",
            json={"name": "New Op", "role": "auditor", "tenantId": TENANT},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.one_event("operator_created")["subject_id"], "admin")

    def test_bulk_update(self):
        resp = self.client.post(
            "/v1/grants/bulk-update", json={"grantIds": ["nope"]}, headers=self.headers
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.one_event("bulk_update")["subject_id"], "admin")


class TestBulkNamesTheOperator(AdminAuditBase):
    env: dict[str, str] = {}
    operator_model = True

    def setUp(self):
        super().setUp()
        from backend.src.auth.operators import create_operator

        self.operator, token = create_operator(
            "Owner", "owner", "raw-owner-token-for-bulk", TENANT
        )
        self.headers = {"Authorization": f"Bearer {token}"}

    def _request(self, requested_by: str) -> str:
        from backend.src.core.models import GrantRequest
        from backend.src.grants.grant_requests import create_grant_request

        return create_grant_request(
            GrantRequest(
                subject_id="agent-1",
                role="agent",
                action="deploy",
                resource="svc/bulk",
                valid_from="2026-01-01T00:00:00Z",
                valid_until="2099-01-01T00:00:00Z",
                requested_by=requested_by,
                reason="bulk test",
            ),
            tenant_id=TENANT,
        ).id

    def _bulk(self, name: str, request_id: str):
        return self.client.post(
            f"/v1/grant-requests/{name}",
            json={"requestIds": [request_id], "reason": "r"},
            headers=self.headers,
        )

    def test_bulk_approve(self):
        resp = self._bulk("bulk-approve", self._request("someone-else"))
        self.assertEqual(resp.status_code, 200, resp.text)
        for action in ("approve_grant_request", "bulk_approve"):
            self.assertEqual(
                self.one_event(action)["subject_id"], self.operator.operator_id
            )

    def test_bulk_approve_refuses_the_callers_own_request(self):
        resp = self._bulk("bulk-approve", self._request(self.operator.operator_id))
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertEqual(self.rows("SELECT id FROM grants"), [])

    def test_bulk_reject(self):
        resp = self._bulk("bulk-reject", self._request("someone-else"))
        self.assertEqual(resp.status_code, 200, resp.text)
        for action in ("deny_grant_request", "bulk_reject"):
            self.assertEqual(
                self.one_event(action)["subject_id"], self.operator.operator_id
            )
