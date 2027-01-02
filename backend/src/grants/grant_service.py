"""GrantService — business logic for grant lifecycle.

Routers call this service; the service owns signing, repo mutations, and audit.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, List, Optional, Tuple

from ..audit import audit_log as _audit_log
from ..core.crypto_signing import sign_grant as _sign_grant
from ..core.models import AuditEvent, Grant
from ..core.repositories import IGrantRepository
from ..core.webhook_dispatcher import dispatch as _webhook_dispatch

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

    from ..core.repositories_sqlalchemy import SqlAlchemyAsyncGrantRepository


def grant_issued_event(
    grant: Grant,
    issued_by: str,
    tenant_id: str,
    workspace_id: str,
) -> AuditEvent:
    """The chain record of an issue: who gave which authority to whom, until when.

    Separate from the ``grant_created: ...`` event, whose subject_id is the
    grantee. Consumers rely on that meaning, so it stays as it is.
    """
    return AuditEvent(
        subject_id=issued_by,
        role="operator",
        action="grant_issued",
        resource=f"grant/{grant.id}",
        approved=True,
        reason=f"grant_issued: to {grant.subject_id}, validUntil {grant.valid_until}",
        matched_grant_id=grant.id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        scope="tenant",
    )


def grant_revoked_event(
    grant_id: str,
    revoked_by: str,
    reason: str,
    tenant_id: str,
    workspace_id: str,
) -> AuditEvent:
    """The chain record of a revocation: who removed which authority and why."""
    return AuditEvent(
        subject_id=revoked_by,
        role="operator",
        action="grant_revoked",
        resource=f"grant/{grant_id}",
        approved=True,
        reason=f"grant_revoked: {reason}",
        matched_grant_id=grant_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        scope="tenant",
    )


def _grant_renewed_event(
    grant_id: str,
    renewed_by: str,
    old_valid_until: str,
    new_valid_until: str,
    tenant_id: str,
    workspace_id: str,
) -> AuditEvent:
    """The chain record of a renewal: who extended which authority, from and to when."""
    return AuditEvent(
        subject_id=renewed_by,
        role="operator",
        action="grant_renewed",
        resource=f"grant/{grant_id}",
        approved=True,
        reason=f"grant_renewed: validUntil {old_valid_until} -> {new_valid_until}",
        matched_grant_id=grant_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        scope="tenant",
    )


class GrantService:
    def __init__(self, repo: IGrantRepository, session: "Session") -> None:
        self._repo = repo
        self._session = session

    def get_grant(
        self,
        grant_id: str,
        tenant_id: str,
        workspace_id: str,
    ) -> Optional[Grant]:
        return self._repo.get(grant_id, tenant_id=tenant_id, workspace_id=workspace_id)

    def list_grants(
        self,
        tenant_id: str,
        workspace_id: str,
        limit: int = 100,
        offset: int = 0,
    ) -> Tuple[List[Grant], int]:
        grants = self._repo.list(
            tenant_id=tenant_id, workspace_id=workspace_id, limit=limit, offset=offset
        )
        total = self._repo.count(tenant_id=tenant_id, workspace_id=workspace_id)
        return grants, total

    def create_grant(
        self,
        grant: Grant,
        tenant_id: str,
        workspace_id: str,
        operator_id: Optional[str] = None,
        *,
        issued_by: str,
    ) -> Grant:
        if operator_id:
            grant.created_by = operator_id
        sig_hex, hash_hex, key_id = _sign_grant(grant)
        grant.signature = sig_hex
        grant.payload_hash = hash_hex
        grant.signing_key_id = key_id
        self._repo.create(grant, tenant_id, workspace_id)
        _audit_log.append_event(
            AuditEvent(
                subject_id=grant.subject_id,
                role=grant.role,
                action=grant.action,
                resource=grant.resource,
                approved=True,
                reason=f"grant_created: {grant.reason}",
                matched_grant_id=grant.id,
                grant_signature_result="valid",
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                scope="tenant",
            ),
            conn=self._session.connection(),
        )
        _audit_log.append_event(
            grant_issued_event(grant, issued_by, tenant_id, workspace_id),
            conn=self._session.connection(),
        )
        return grant

    def revoke_grant(
        self,
        grant_id: str,
        tenant_id: str,
        workspace_id: str,
        revoked_by: str,
        reason: str,
    ) -> bool:
        result = self._repo.revoke(
            grant_id, revoked_by, reason, tenant_id=tenant_id, workspace_id=workspace_id
        )
        if result:
            # Same-session append: an audit failure propagates and rolls the
            # revocation back with it — authority is never removed unwitnessed.
            _audit_log.append_event(
                grant_revoked_event(grant_id, revoked_by, reason, tenant_id, workspace_id),
                conn=self._session.connection(),
            )
        return result

    def renew_grant(
        self,
        grant_id: str,
        new_valid_until: str,
        renewed_by: str,
        tenant_id: str,
        workspace_id: str,
    ) -> Optional[Grant]:
        grant = self._repo.get(grant_id, tenant_id=tenant_id, workspace_id=workspace_id)
        if grant is None or grant.revoked:
            return None
        old_valid_until = grant.valid_until
        # validUntil is part of the signed canonical payload: re-sign over the
        # new date, then land date + signature material in one guarded UPDATE.
        grant.valid_until = new_valid_until
        sig_hex, hash_hex, key_id = _sign_grant(grant)
        grant.signature = sig_hex
        grant.payload_hash = hash_hex
        grant.signing_key_id = key_id
        renewed = self._repo.renew(
            grant_id,
            new_valid_until,
            sig_hex,
            hash_hex,
            key_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        if not renewed:
            return None
        # Same-session append: an audit failure propagates and rolls the
        # renewal back with it — authority is never extended unwitnessed.
        _audit_log.append_event(
            _grant_renewed_event(
                grant_id, renewed_by, old_valid_until, new_valid_until, tenant_id, workspace_id
            ),
            conn=self._session.connection(),
        )
        return grant


class AsyncGrantService:
    """Async version of GrantService — uses AsyncSession and async repositories."""

    def __init__(self, repo: "SqlAlchemyAsyncGrantRepository", session: "AsyncSession") -> None:
        from ..core.repositories_sqlalchemy import SqlAlchemyAsyncGrantRepository  # noqa: F401
        self._repo = repo
        self._session = session

    async def get_grant(
        self,
        grant_id: str,
        tenant_id: str,
        workspace_id: str,
    ) -> Optional[Grant]:
        return await self._repo.get(grant_id, tenant_id=tenant_id, workspace_id=workspace_id)

    async def list_grants(
        self,
        tenant_id: str,
        workspace_id: str,
        limit: int = 100,
        offset: int = 0,
    ) -> Tuple[List[Grant], int]:
        grants = await self._repo.list(
            tenant_id=tenant_id, workspace_id=workspace_id, limit=limit, offset=offset
        )
        total = await self._repo.count(tenant_id=tenant_id, workspace_id=workspace_id)
        return grants, total

    async def create_grant(
        self,
        grant: Grant,
        tenant_id: str,
        workspace_id: str,
        operator_id: Optional[str] = None,
        *,
        issued_by: str,
    ) -> Grant:
        if operator_id:
            grant.created_by = operator_id
        sig_hex, hash_hex, key_id = _sign_grant(grant)
        grant.signature = sig_hex
        grant.payload_hash = hash_hex
        grant.signing_key_id = key_id
        await self._repo.create(grant, tenant_id, workspace_id)
        event = AuditEvent(
            subject_id=grant.subject_id,
            role=grant.role,
            action=grant.action,
            resource=grant.resource,
            approved=True,
            reason=f"grant_created: {grant.reason}",
            matched_grant_id=grant.id,
            grant_signature_result="valid",
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            scope="tenant",
        )
        await self._session.run_sync(
            lambda sync_sess: _audit_log.append_event(event, conn=sync_sess.connection())
        )
        issued = grant_issued_event(grant, issued_by, tenant_id, workspace_id)
        await self._session.run_sync(
            lambda sync_sess: _audit_log.append_event(issued, conn=sync_sess.connection())
        )
        await _webhook_dispatch(
            "grant.created",
            {
                "id": grant.id,
                "subject_id": grant.subject_id,
                "role": grant.role,
                "action": grant.action,
                "resource": grant.resource,
                "valid_from": grant.valid_from,
                "valid_until": grant.valid_until,
                "created_by": grant.created_by,
            },
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        return grant

    async def revoke_grant(
        self,
        grant_id: str,
        tenant_id: str,
        workspace_id: str,
        revoked_by: str,
        reason: str,
    ) -> bool:
        result = await self._repo.revoke(
            grant_id, revoked_by, reason, tenant_id=tenant_id, workspace_id=workspace_id
        )
        if result:
            # Same-session append (the request session commits at dependency
            # exit): an audit failure propagates and rolls the revocation back
            # with it — authority is never removed unwitnessed.
            event = grant_revoked_event(grant_id, revoked_by, reason, tenant_id, workspace_id)
            await self._session.run_sync(
                lambda sync_sess: _audit_log.append_event(event, conn=sync_sess.connection())
            )
            await _webhook_dispatch(
                "grant.revoked",
                {"id": grant_id, "revoked_by": revoked_by, "reason": reason},
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            )
        return result

    async def renew_grant(
        self,
        grant_id: str,
        new_valid_until: str,
        renewed_by: str,
        tenant_id: str,
        workspace_id: str,
    ) -> Optional[Grant]:
        grant = await self._repo.get(grant_id, tenant_id=tenant_id, workspace_id=workspace_id)
        if grant is None or grant.revoked:
            return None
        old_valid_until = grant.valid_until
        # validUntil is part of the signed canonical payload: re-sign over the
        # new date, then land date + signature material in one guarded UPDATE.
        grant.valid_until = new_valid_until
        sig_hex, hash_hex, key_id = _sign_grant(grant)
        grant.signature = sig_hex
        grant.payload_hash = hash_hex
        grant.signing_key_id = key_id
        renewed = await self._repo.renew(
            grant_id,
            new_valid_until,
            sig_hex,
            hash_hex,
            key_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        if not renewed:
            return None
        # Same-session append (the request session commits at dependency
        # exit): an audit failure propagates and rolls the renewal back with
        # it — authority is never extended unwitnessed.
        event = _grant_renewed_event(
            grant_id, renewed_by, old_valid_until, new_valid_until, tenant_id, workspace_id
        )
        await self._session.run_sync(
            lambda sync_sess: _audit_log.append_event(event, conn=sync_sess.connection())
        )
        await _webhook_dispatch(
            "grant.renewed",
            {
                "id": grant_id,
                "renewed_by": renewed_by,
                "old_valid_until": old_valid_until,
                "valid_until": new_valid_until,
            },
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        return grant
