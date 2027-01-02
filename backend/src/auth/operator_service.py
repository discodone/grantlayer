"""OperatorService — business logic for operator lifecycle.

Handles create/revoke/rotate/list for operators.
"""

from __future__ import annotations

import secrets as _secrets_mod
from typing import TYPE_CHECKING, List, Optional, Tuple

from ..audit import audit_log as _audit_log
from ..core.repositories import IOperatorRepository
from .operators import (
    DEFAULT_TOKEN_TTL_DAYS,
    Operator,
    _operator_to_safe_dict,
    operator_bootstrapped_event,
    operator_token_rotated_event,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

    from ..core.repositories_sqlalchemy import SqlAlchemyAsyncOperatorRepository


class OperatorService:
    def __init__(self, repo: IOperatorRepository, session: "Session") -> None:
        self._repo = repo
        self._session = session

    def create_operator(
        self,
        name: str,
        role: str,
        tenant_id: str,
        ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
        token: Optional[str] = None,
    ) -> Tuple[Operator, str]:
        raw_token = token if token is not None else _secrets_mod.token_urlsafe(32)
        return self._repo.create(name, role, raw_token, tenant_id, ttl_days)

    def revoke_operator(self, operator_id: str) -> bool:
        return self._repo.revoke(operator_id)

    def rotate_token(
        self,
        operator_id: str,
        ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
        *,
        rotated_by: str,
    ) -> Optional[str]:
        op = self._repo.get(operator_id)
        if op is None:
            return None
        token = self._repo.rotate_token(operator_id, ttl_days)
        if token is None:
            return None
        # Same-session append: an audit failure rolls the rotation back with it.
        _audit_log.append_event(
            operator_token_rotated_event(op, rotated_by, ttl_days),
            conn=self._session.connection(),
        )
        return token

    def get_operator_safe(self, operator_id: str) -> Optional[dict]:
        op = self._repo.get_any(operator_id)
        if op is None:
            return None
        return _operator_to_safe_dict(op)

    def list_operators_for_admin(self, caller_tenant_id: Optional[str] = None) -> List[dict]:
        """List operators, scoped to ``caller_tenant_id`` when the caller is tenant-bound.

        A deployment-level admin passes ``None`` and sees every tenant; a tenant-scoped
        admin passes its own tenant so the query never returns another tenant's rows.
        """
        operators = self._repo.list(tenant_id=caller_tenant_id)
        return [_operator_to_safe_dict(op) for op in operators]

    def bootstrap(self) -> None:
        op = self._repo.bootstrap_if_needed()
        if op is not None:
            _audit_log.append_event(
                operator_bootstrapped_event(op), conn=self._session.connection()
            )


class AsyncOperatorService:
    """Async version of OperatorService — uses AsyncSession-based async repository."""

    def __init__(
        self, repo: "SqlAlchemyAsyncOperatorRepository", session: "AsyncSession"
    ) -> None:
        self._repo = repo
        self._session = session

    async def create_operator(
        self,
        name: str,
        role: str,
        tenant_id: str,
        ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
        token: Optional[str] = None,
    ) -> "Tuple[Operator, str]":
        raw_token = token if token is not None else _secrets_mod.token_urlsafe(32)
        return await self._repo.create(name, role, raw_token, tenant_id, ttl_days)

    async def revoke_operator(self, operator_id: str) -> bool:
        return await self._repo.revoke(operator_id)

    async def rotate_token(
        self,
        operator_id: str,
        ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
        *,
        rotated_by: str,
    ) -> Optional[str]:
        op = await self._repo.get(operator_id)
        if op is None:
            return None
        token = await self._repo.rotate_token(operator_id, ttl_days)
        if token is None:
            return None
        # Same-session append: an audit failure rolls the rotation back with it.
        event = operator_token_rotated_event(op, rotated_by, ttl_days)
        await self._session.run_sync(
            lambda sync_sess: _audit_log.append_event(event, conn=sync_sess.connection())
        )
        return token

    async def get_operator_safe(self, operator_id: str) -> Optional[dict]:
        op = await self._repo.get_any(operator_id)
        if op is None:
            return None
        return _operator_to_safe_dict(op)

    async def list_operators_for_admin(self, caller_tenant_id: Optional[str] = None) -> "List[dict]":
        """List operators, scoped to ``caller_tenant_id`` when the caller is tenant-bound.

        A deployment-level admin passes ``None`` and sees every tenant; a tenant-scoped
        admin passes its own tenant so the query never returns another tenant's rows.
        """
        operators = await self._repo.list(tenant_id=caller_tenant_id)
        return [_operator_to_safe_dict(op) for op in operators]
