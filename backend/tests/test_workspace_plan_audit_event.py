"""A plan change must be witnessed: who, which workspace, from what to what.

PATCH /v1/workspaces/{id}/plan changes the plan tier and the rate-limit
override but wrote no audit event.

Self-provisions SQLite (listed in _sqlite_only_modules.py).
"""

from unittest import mock

from backend.tests._admin_audit_base import TENANT, AdminAuditBase, failing_append

_NOW = "2026-01-01T00:00:00Z"


class TestWorkspacePlanAuditEvent(AdminAuditBase):
    def setUp(self):
        super().setUp()
        self.write(
            "INSERT INTO workspaces (id, tenant_id, name, slug, owner_id, status, "
            "created_at, updated_at, plan_tier) "
            "VALUES ('ws-plan', :t, 'n', 'plan-slug', 'o', 'active', :now, :now, 'free')",
            t=TENANT, now=_NOW,
        )

    def _patch(self, headers=None, workspace_id="ws-plan", **body):
        return self.client.patch(
            f"/v1/workspaces/{workspace_id}/plan",
            json=body or {"plan_tier": "pro", "rate_limit_override": 500},
            headers=headers or self.jwt("alice"),
        )

    def _plan(self):
        row = self.rows(
            "SELECT plan_tier, rate_limit_override FROM workspaces WHERE id='ws-plan'"
        )[0]
        return row["plan_tier"], row["rate_limit_override"]

    def test_change_is_witnessed(self):
        resp = self._patch()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._plan(), ("pro", 500))
        event = self.one_event("workspace_plan_updated")
        self.assertEqual(event["subject_id"], "alice")
        self.assertEqual(event["resource"], "workspace/ws-plan")
        self.assertEqual(event["workspace_id"], "ws-plan")
        self.assertEqual(event["tenant_id"], TENANT)
        self.assertEqual(event["scope"], "tenant_admin")
        self.assertEqual(
            event["reason"],
            "workspace_plan_updated: planTier free -> pro, "
            "rateLimitOverride none -> 500",
        )
        self.assert_chain_valid()

    def test_second_change_records_the_previous_values(self):
        self._patch()
        self._patch(plan_tier="enterprise")
        self.assertEqual(
            self.events("workspace_plan_updated")[1]["reason"],
            "workspace_plan_updated: planTier pro -> enterprise, "
            "rateLimitOverride 500 -> none",
        )

    def test_audit_failure_rolls_the_change_back(self):
        with mock.patch(
            "backend.src.api.routers.workspaces.append_event", failing_append
        ):
            resp = self._patch()
        self.assertEqual(resp.status_code, 500, resp.text)
        self.assertEqual(self._plan(), ("free", None))

    def test_refused_changes_write_no_event(self):
        self.assertEqual(self._patch(plan_tier="gold").status_code, 422)
        self.assertEqual(self._patch(workspace_id="missing").status_code, 404)
        foreign = self.jwt("mallory", tenant_id="other-tenant")
        self.assertEqual(self._patch(headers=foreign).status_code, 403)
        self.assertEqual(self.events("workspace_plan_updated"), [])
        self.assertEqual(self._plan(), ("free", None))
