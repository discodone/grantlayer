"""Pydantic models for GrantLayer API response shapes.

Fields that 0.2.0 declared but the API does not return (for example
``Grant.tenantId``) are kept and stay None.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator


class ResultPage(list):
    """One page of results: the list of its items, readable like the JSON page too.

    ``for grant in page`` and ``page[0]`` work on the items, ``page["total"]``
    and ``page.get("nextCursor")`` on the page object the API returned.
    """

    def __init__(self, page: Dict[str, Any]) -> None:
        super().__init__(page["items"])
        self._page = page

    def __getitem__(self, key: Any) -> Any:
        return self._page[key] if isinstance(key, str) else super().__getitem__(key)

    def __contains__(self, item: object) -> bool:
        return item in self._page if isinstance(item, str) else super().__contains__(item)

    def get(self, key: str, default: Any = None) -> Any:
        return self._page.get(key, default)

    def keys(self) -> Any:
        return self._page.keys()

    def values(self) -> Any:
        return self._page.values()

    def items(self) -> Any:
        return self._page.items()


class Grant(BaseModel):
    id: Optional[str] = None
    subjectId: Optional[str] = None
    role: Optional[str] = None
    action: Optional[str] = None
    resource: Optional[str] = None
    validFrom: Optional[str] = None
    validUntil: Optional[str] = None
    createdBy: Optional[str] = None
    reason: Optional[str] = None
    revoked: Optional[bool] = None
    createdAt: Optional[str] = None
    signatureValid: Optional[bool] = None
    signaturePresent: Optional[bool] = None
    signature: Optional[str] = None
    signingKeyId: Optional[str] = None
    payloadHash: Optional[str] = None
    maxUses: Optional[int] = None
    useCount: Optional[int] = None
    constraints: Optional[Dict[str, Any]] = None
    revokedBy: Optional[str] = None
    revokedReason: Optional[str] = None
    revokedAt: Optional[str] = None
    tenantId: Optional[str] = None
    workspaceId: Optional[str] = None

    model_config = {"extra": "allow"}


class GrantRequest(BaseModel):
    id: Optional[str] = None
    subjectId: Optional[str] = None
    role: Optional[str] = None
    action: Optional[str] = None
    resource: Optional[str] = None
    validFrom: Optional[str] = None
    validUntil: Optional[str] = None
    reason: Optional[str] = None
    status: Optional[str] = None
    createdAt: Optional[str] = None
    updatedAt: Optional[str] = None
    requestedBy: Optional[str] = None
    approvedBy: Optional[str] = None
    approvedAt: Optional[str] = None
    deniedBy: Optional[str] = None
    deniedAt: Optional[str] = None
    denialReason: Optional[str] = None
    revokedBy: Optional[str] = None
    revokedAt: Optional[str] = None
    revokedReason: Optional[str] = None
    grantId: Optional[str] = None
    requesterId: Optional[str] = None
    tenantId: Optional[str] = None
    workspaceId: Optional[str] = None

    model_config = {"extra": "allow"}


class GrantExecution(BaseModel):
    id: Optional[str] = None
    grantId: Optional[str] = None
    agentId: Optional[str] = None
    action: Optional[str] = None
    resource: Optional[str] = None
    outcome: Optional[str] = None
    executedAt: Optional[str] = None
    grantRequestId: Optional[str] = None
    operatorId: Optional[str] = None
    challengeId: Optional[str] = None
    challengeResult: Optional[str] = None
    policyResult: Optional[str] = None
    result: Optional[str] = None
    errorCode: Optional[str] = None
    auditEventId: Optional[str] = None
    metadataJson: Optional[str] = None

    model_config = {"extra": "allow"}


class AuditEvent(BaseModel):
    """An audit event. The API returns this one resource in snake_case."""

    id: Optional[str] = None
    subject_id: Optional[str] = None
    matched_grant_id: Optional[str] = None
    challenge_id: Optional[str] = None
    challenge_present: Optional[bool] = None
    challenge_result: Optional[str] = None
    grant_signature_result: Optional[str] = None
    row_hash: Optional[str] = None
    prev_hash: Optional[str] = None
    tenant_id: Optional[str] = None
    workspace_id: Optional[str] = None
    scope: Optional[str] = None
    # Names of 0.2.0, filled from their snake_case counterparts.
    subjectId: Optional[str] = None
    role: Optional[str] = None
    action: Optional[str] = None
    resource: Optional[str] = None
    approved: Optional[bool] = None
    reason: Optional[str] = None
    matchedGrantId: Optional[str] = None
    timestamp: Optional[str] = None
    seq: Optional[int] = None

    model_config = {"extra": "allow"}

    @model_validator(mode="before")
    @classmethod
    def _fill_camel_case_names(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {
            **data,
            "subjectId": data.get("subjectId", data.get("subject_id")),
            "matchedGrantId": data.get("matchedGrantId", data.get("matched_grant_id")),
        }


class EvidenceVerification(BaseModel):
    executionId: Optional[str] = None
    status: Optional[str] = None
    verifiedAt: Optional[str] = None
    reason: Optional[str] = None
    valid: Optional[bool] = None
    checks: Optional[List[Any]] = None

    model_config = {"extra": "allow"}


class WebhookSubscription(BaseModel):
    id: Optional[str] = None
    url: Optional[str] = None
    events: Optional[List[str]] = None
    active: Optional[bool] = None
    tenantId: Optional[str] = None
    workspaceId: Optional[str] = None
    createdAt: Optional[str] = None
    createdBy: Optional[str] = None

    model_config = {"extra": "allow"}


class Operator(BaseModel):
    operatorId: Optional[str] = None
    name: Optional[str] = None
    role: Optional[str] = None
    active: Optional[bool] = None
    tenantId: Optional[str] = None
    createdAt: Optional[str] = None
    expiresAt: Optional[str] = None

    model_config = {"extra": "allow"}


class AuthToken(BaseModel):
    access_token: str
    token_type: Optional[str] = "bearer"
    expires_in: Optional[int] = None

    model_config = {"extra": "allow"}


class PolicyRequirement(BaseModel):
    id: Optional[str] = None
    action: Optional[str] = None
    resource: Optional[str] = None
    policy: Optional[Any] = None

    model_config = {"extra": "allow"}


class CursorPage(BaseModel):
    items: Optional[List[Any]] = Field(default_factory=list)
    nextCursor: Optional[str] = None
    total: Optional[int] = None

    model_config = {"extra": "allow"}
