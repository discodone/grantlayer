"""Workspace management endpoints — plan tier, CRUD."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...audit.audit_log import append_event
from ...core.db import get_async_db
from ...core.models import AuditEvent
from ...core.orm import Workspace
from ..deps import AdminScope, require_admin_scope

router = APIRouter(prefix="/workspaces", tags=["workspaces"])

_VALID_TIERS = {"free", "pro", "enterprise"}


class PlanUpdateRequest(BaseModel):
    plan_tier: str
    rate_limit_override: Optional[int] = None


def _or_none(value: Optional[int]) -> str:
    return "none" if value is None else str(value)


@router.get("", response_model=list[dict[str, Any]])
async def list_workspaces(
    scope: AdminScope = Depends(require_admin_scope),
    db: AsyncSession = Depends(get_async_db),
) -> Any:
    # Data-layer scoping: a tenant-scoped admin only sees its own tenant's workspaces;
    # a deployment admin (tenant_filter is None) sees all of them.
    if scope.tenant_filter is None:
        result = await db.execute(
            text(
                "SELECT id, tenant_id, name, slug, owner_id, status, description, "
                "plan_tier, rate_limit_override, created_at, updated_at "
                "FROM workspaces ORDER BY created_at DESC"
            )
        )
    else:
        result = await db.execute(
            text(
                "SELECT id, tenant_id, name, slug, owner_id, status, description, "
                "plan_tier, rate_limit_override, created_at, updated_at "
                "FROM workspaces WHERE tenant_id = :t ORDER BY created_at DESC"
            ),
            {"t": scope.tenant_filter},
        )
    rows = result.mappings().all()
    return [dict(r) for r in rows]


@router.get("/{workspace_id}", response_model=dict[str, Any])
async def get_workspace(
    workspace_id: str,
    scope: AdminScope = Depends(require_admin_scope),
    db: AsyncSession = Depends(get_async_db),
) -> Any:
    result = await db.execute(
        text(
            "SELECT id, tenant_id, name, slug, owner_id, status, description, "
            "plan_tier, rate_limit_override, created_at, updated_at "
            "FROM workspaces WHERE id = :id"
        ),
        {"id": workspace_id},
    )
    row = result.mappings().first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "Workspace not found",
                "errorCode": "workspace_not_found",
                "reason": "The requested workspace does not exist.",
            },
        )
    # A tenant-scoped admin may only read workspaces in its own tenant.
    scope.assert_target(row.get("tenant_id"))
    return dict(row)


@router.patch("/{workspace_id}/plan", response_model=dict[str, Any])
async def update_workspace_plan(
    workspace_id: str,
    body: PlanUpdateRequest,
    scope: AdminScope = Depends(require_admin_scope),
    db: AsyncSession = Depends(get_async_db),
) -> Any:
    if body.plan_tier not in _VALID_TIERS:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "Invalid plan_tier",
                "errorCode": "invalid_plan_tier",
                "reason": f"plan_tier must be one of: {', '.join(sorted(_VALID_TIERS))}",
            },
        )

    if body.rate_limit_override is not None and body.rate_limit_override < 0:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "Invalid rate_limit_override",
                "errorCode": "invalid_rate_limit_override",
                "reason": "rate_limit_override must be a non-negative integer.",
            },
        )

    # Resolve the target workspace's tenant before mutating so a tenant-scoped
    # admin cannot change another tenant's plan. The row lock (PostgreSQL) keeps
    # the old values in the audit event true under concurrent changes.
    target = await db.execute(
        select(Workspace.tenant_id, Workspace.plan_tier, Workspace.rate_limit_override)
        .where(Workspace.id == workspace_id)
        .with_for_update()
    )
    target_row = target.mappings().first()
    if target_row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "Workspace not found",
                "errorCode": "workspace_not_found",
                "reason": "The requested workspace does not exist.",
            },
        )
    scope.assert_target(target_row.get("tenant_id"))
    actor = scope.actor

    now = datetime.now(timezone.utc).isoformat()
    update_result = await db.execute(
        text(
            "UPDATE workspaces SET plan_tier=:tier, rate_limit_override=:override, "
            "updated_at=:now WHERE id=:id"
        ),
        {
            "tier": body.plan_tier,
            "override": body.rate_limit_override,
            "now": now,
            "id": workspace_id,
        },
    )
    if getattr(update_result, "rowcount", 1) == 0:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "Workspace not found",
                "errorCode": "workspace_not_found",
                "reason": "The requested workspace does not exist.",
            },
        )

    event = AuditEvent(
        subject_id=actor,
        role="admin",
        action="workspace_plan_updated",
        resource=f"workspace/{workspace_id}",
        approved=True,
        reason=(
            "workspace_plan_updated: "
            f"planTier {target_row['plan_tier']} -> {body.plan_tier}, "
            f"rateLimitOverride {_or_none(target_row['rate_limit_override'])} -> "
            f"{_or_none(body.rate_limit_override)}"
        ),
        tenant_id=target_row["tenant_id"],
        workspace_id=workspace_id,
        scope="tenant_admin",
    )
    # Same session as the UPDATE, before the commit: a plan never changes unwitnessed.
    await db.run_sync(lambda s: append_event(event, conn=s.connection()))
    await db.commit()

    fetch = await db.execute(
        text(
            "SELECT id, tenant_id, name, slug, owner_id, status, "
            "plan_tier, rate_limit_override, created_at, updated_at "
            "FROM workspaces WHERE id=:id"
        ),
        {"id": workspace_id},
    )
    row = fetch.mappings().first()
    return dict(row) if row else {}
