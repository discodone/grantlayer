"""GrantLayer Python SDK — sync and async clients.

What is sent more than once
---------------------------
Only requests that are safe to repeat are retried after a timeout, a lost
connection, 429 or 5xx: reads, the token login and deleting a webhook. Anything
else that changes state is sent once and its failure is raised.

If the server answers 401 the client logs in again with the stored credentials
and sends the refused request a second time. ``exercise()`` is exempt even from
that: it can consume a grant, so it leaves the client exactly once.
"""

from __future__ import annotations

import asyncio
import time
import warnings
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from .exceptions import (
    GrantLayerAuthError,
    GrantLayerConnectionError,
    GrantLayerDeniedError,
    GrantLayerError,
    GrantLayerHTTPError,
    GrantLayerNotFoundError,
    GrantLayerRateLimitError,
    GrantLayerResponseError,
    GrantLayerServerError,
    GrantLayerTimeoutError,
    GrantLayerValidationError,
)
from .models import ResultPage

_TOKEN_PATH = "/v1/auth/token"
_DEFAULT_RETRY_AFTER = 60
# Longest wait between two attempts. A longer Retry-After is raised to the caller.
_MAX_WAIT_SECONDS = 30
# Renew a token this long before the server would reject it.
_TOKEN_MARGIN_SECONDS = 30


def _parse_retry_after(value: Optional[str]) -> Optional[int]:
    """Seconds from a Retry-After header (number or HTTP date), None if unusable."""
    if not value:
        return None
    if value.strip().isdecimal():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, round((when - datetime.now(timezone.utc)).total_seconds()))


def _parse_response(response: Any) -> Any:
    status = response.status_code
    if 200 <= status < 300:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise GrantLayerResponseError(
                f"HTTP {status} with a body that is not JSON; is base_url a GrantLayer API?"
            ) from exc

    try:
        detail = response.json()
    except ValueError:
        detail = response.text

    if status == 429:
        asked = _parse_retry_after(response.headers.get("Retry-After"))
        error = GrantLayerRateLimitError(
            status, detail, _DEFAULT_RETRY_AFTER if asked is None else asked
        )
        error.server_wait = asked
        raise error
    if status == 403 and isinstance(detail, dict) and detail.get("approved") is False:
        raise GrantLayerDeniedError(status, detail)
    if status in (401, 403):
        raise GrantLayerAuthError(status, detail)
    if status == 404:
        raise GrantLayerNotFoundError(status, detail)
    if status in (400, 422):
        raise GrantLayerValidationError(status, detail)
    if status >= 500:
        raise GrantLayerServerError(status, detail)
    raise GrantLayerHTTPError(status, detail)


def _transport_error(exc: httpx.RequestError, repeatable: bool) -> GrantLayerConnectionError:
    never_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    hint = (
        ""
        if repeatable or never_sent
        else " The request was not repeated; it may have been processed."
    )
    if isinstance(exc, httpx.TimeoutException):
        return GrantLayerTimeoutError(f"Request timed out: {exc}{hint}")
    return GrantLayerConnectionError(f"Connection failed: {exc}{hint}")


def _retry_wait(exc: GrantLayerError, attempt: int, max_attempts: int) -> Optional[float]:
    """Seconds to wait before the next attempt, or None to give up."""
    if attempt >= max_attempts:
        return None
    if isinstance(exc, GrantLayerServerError) and exc.status_code == 501:
        return None  # not configured on this instance; waiting does not help
    if isinstance(exc, GrantLayerRateLimitError) and exc.server_wait is not None:
        return exc.server_wait if exc.server_wait <= _MAX_WAIT_SECONDS else None
    return min(2 ** (attempt - 1), _MAX_WAIT_SECONDS)


def _seg(value: str) -> str:
    """Escape one path segment."""
    return quote(str(value), safe="")


def _page(data: Any) -> Any:
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return ResultPage(data)
    return data


def _query(filters: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return {key: value for key, value in filters.items() if value is not None} or None


def _grant_query(filters: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``nextCursor`` of /v1/grants is an offset, and offset is all the server reads."""
    query = dict(filters)
    cursor = query.pop("cursor", None)
    if cursor is not None:
        query["offset"] = cursor
    return _query(query)


def _api_key_body(
    name: str,
    scopes: Optional[List[str]],
    expires_at: Optional[str],
    subject_id: Optional[str],
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"name": name, "scopes": ["read_write"] if scopes is None else scopes}
    if expires_at:
        body["expires_at"] = expires_at
    if subject_id:
        body["subjectId"] = subject_id
    return body


def _warn_no_endpoint(method: str, instead: str) -> None:
    warnings.warn(
        f"{method}() has no endpoint on the server and always fails; {instead}",
        DeprecationWarning,
        stacklevel=3,
    )


class _ClientState:
    """Connection settings and login shared by both clients."""

    def __init__(
        self,
        base_url: str,
        token: Optional[str],
        timeout: float,
        max_retries: int,
        workspace_id: Optional[str],
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._max_retries = max_retries
        self._workspace_id = workspace_id
        self._operator_id: Optional[str] = None
        self._operator_secret: Optional[str] = None
        self._token_renew_at: Optional[float] = None

    def _copy_login_to(self, other: "_ClientState") -> None:
        other._operator_id = self._operator_id
        other._operator_secret = self._operator_secret
        other._token_renew_at = self._token_renew_at

    def _remember_login(self, operator_id: str, secret: str, data: Dict[str, Any]) -> str:
        token: str = data["access_token"]
        self._token = token
        self._operator_id = operator_id
        self._operator_secret = secret
        lifetime = data.get("expires_in")
        self._token_renew_at = (
            time.monotonic() + lifetime - _TOKEN_MARGIN_SECONDS if lifetime else None
        )
        return token

    def _can_login(self) -> bool:
        return self._operator_id is not None and self._operator_secret is not None

    def _token_is_old(self) -> bool:
        return (
            self._can_login()
            and self._token_renew_at is not None
            and time.monotonic() >= self._token_renew_at
        )

    def _headers(self, workspace_id: Optional[str] = None) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        workspace = workspace_id or self._workspace_id
        if workspace:
            headers["X-Workspace-ID"] = workspace
        return headers


class GrantLayerClient(_ClientState):
    """Synchronous HTTP client for the GrantLayer API.

    ``timeout`` is in seconds. ``max_retries`` is the total number of attempts
    for requests that are safe to repeat (see the module docstring).
    """

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        timeout: float = 10.0,
        max_retries: int = 3,
        _http_client: Optional[Any] = None,
        _workspace_id: Optional[str] = None,
    ) -> None:
        super().__init__(base_url, token, timeout, max_retries, _workspace_id)
        self._http_client = _http_client

    def with_workspace(self, workspace_id: str) -> "GrantLayerClient":
        """Return a new client scoped to the given workspace_id."""
        clone = GrantLayerClient(
            base_url=self._base_url,
            token=self._token,
            timeout=self._timeout,
            max_retries=self._max_retries,
            _http_client=self._http_client,
            _workspace_id=workspace_id,
        )
        self._copy_login_to(clone)
        return clone

    def _send(self, method: str, path: str, *, json: Any, params: Any, headers: Dict[str, str], repeatable: bool) -> Any:
        try:
            if self._http_client is not None:
                response = self._http_client.request(
                    method, path, json=json, params=params, headers=headers
                )
            else:
                with httpx.Client(base_url=self._base_url, timeout=self._timeout) as client:
                    response = client.request(
                        method, path, json=json, params=params, headers=headers
                    )
        except httpx.RequestError as exc:
            raise _transport_error(exc, repeatable) from exc
        return _parse_response(response)

    def _req(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Optional[Dict[str, Any]] = None,
        workspace_id: Optional[str] = None,
        repeatable: Optional[bool] = None,
        resend_after_login: bool = True,
    ) -> Any:
        if repeatable is None:
            repeatable = method == "GET"
        if path != _TOKEN_PATH and self._token_is_old():
            self.authenticate(self._operator_id, self._operator_secret)  # type: ignore[arg-type]
        attempt = 1
        while True:
            try:
                return self._send(
                    method, path, json=json, params=params,
                    headers=self._headers(workspace_id), repeatable=repeatable,
                )
            except GrantLayerAuthError as exc:
                if exc.status_code != 401 or not resend_after_login or not self._can_login():
                    raise
                resend_after_login = False
                try:
                    self.authenticate(self._operator_id, self._operator_secret)  # type: ignore[arg-type]
                except GrantLayerError as login_error:
                    raise exc from login_error
            except (GrantLayerConnectionError, GrantLayerRateLimitError, GrantLayerServerError) as exc:
                wait = _retry_wait(exc, attempt, self._max_retries) if repeatable else None
                if wait is None:
                    raise
                time.sleep(wait)
                attempt += 1

    # ── Auth ───────────────────────────────────────────────────────────────

    def authenticate(self, operator_id: str, secret: str) -> str:
        """Exchange credentials for a JWT, which the client keeps and renews."""
        data = self._req(
            "POST", _TOKEN_PATH, json={"operator_id": operator_id, "secret": secret},
            repeatable=True, resend_after_login=False,
        )
        return self._remember_login(operator_id, secret, data)

    # ── Exercise ───────────────────────────────────────────────────────────

    def exercise(self, **kwargs: Any) -> dict:
        """Ask whether the subject may act now, and record the decision.

        Takes the API fields: ``subjectId``, ``role``, ``action``, ``resource``
        and optionally ``challengeId``, ``attemptedFeeLovelace``,
        ``walletBalanceLovelace``. Returns the decision if it is "allowed" and
        raises ``GrantLayerDeniedError`` (with ``.decision``) otherwise.

        An allowed exercise can use up the grant, so the request is never sent
        twice. After a ``GrantLayerConnectionError`` the outcome is unknown:
        look it up with ``list_executions()`` before trying again.
        """
        return self._req(
            "POST", "/v1/exercise", json=kwargs, repeatable=False, resend_after_login=False
        )

    # ── Grants ─────────────────────────────────────────────────────────────

    def create_grant(self, **kwargs: Any) -> dict:
        return self._req("POST", "/v1/grants", json=kwargs)

    def get_grant(self, grant_id: str) -> dict:
        return self._req("GET", f"/v1/grants/{_seg(grant_id)}")

    def list_grants(self, **filters: Any) -> ResultPage:
        """One page of grants. Filters: ``limit``, ``offset`` or ``cursor``."""
        return _page(self._req("GET", "/v1/grants", params=_grant_query(filters)))

    def revoke_grant(self, grant_id: str, reason: str = "") -> dict:
        return self._req("POST", f"/v1/grants/{_seg(grant_id)}/revoke", json={"reason": reason})

    def bulk_update_grants(self, grant_ids: List[str], **update: Any) -> dict:
        return self._req("POST", "/v1/grants/bulk-update", json={"grantIds": grant_ids, **update})

    # ── Grant Requests ─────────────────────────────────────────────────────

    def create_grant_request(self, **kwargs: Any) -> dict:
        return self._req("POST", "/v1/grant-requests", json=kwargs)

    def get_grant_request(self, request_id: str) -> dict:
        return self._req("GET", f"/v1/grant-requests/{_seg(request_id)}")

    def list_grant_requests(self, **filters: Any) -> Any:
        """One page as the API returns it. Filters: ``status``, ``limit``, ``offset``."""
        return self._req("GET", "/v1/grant-requests", params=_query(filters))

    def approve_grant_request(self, request_id: str, reason: str = "") -> dict:
        """Approve a request. The API does not store ``reason`` for approvals."""
        return self._req("POST", f"/v1/grant-requests/{_seg(request_id)}/approve", json={"reason": reason})

    def deny_grant_request(self, request_id: str, reason: str = "") -> dict:
        """Deny a request. The API refuses an empty ``reason``."""
        return self._req("POST", f"/v1/grant-requests/{_seg(request_id)}/deny", json={"reason": reason})

    def bulk_approve_grant_requests(self, request_ids: List[str], reason: str = "") -> dict:
        return self._req("POST", "/v1/grant-requests/bulk-approve", json={"requestIds": request_ids, "reason": reason})

    def bulk_reject_grant_requests(self, request_ids: List[str], reason: str = "") -> dict:
        return self._req("POST", "/v1/grant-requests/bulk-reject", json={"requestIds": request_ids, "reason": reason})

    # ── Grant Executions ────────────────────────────────────────────────────

    def create_execution(self, **kwargs: Any) -> dict:
        """Deprecated: executions are recorded by ``exercise()``."""
        _warn_no_endpoint("create_execution", "executions are recorded by exercise()")
        return self._req("POST", "/v1/grant-executions", json=kwargs)

    def get_execution(self, execution_id: str) -> dict:
        return self._req("GET", f"/v1/grant-executions/{_seg(execution_id)}")

    def list_executions(self, **filters: Any) -> ResultPage:
        """One page. Filters: ``grantId``, ``operatorId``, ``limit``, ``offset``."""
        return _page(self._req("GET", "/v1/grant-executions", params=_query(filters)))

    # ── Audit Events ────────────────────────────────────────────────────────

    def get_audit_log(self, **filters: Any) -> Any:
        """One page as the API returns it. Filters: ``limit``, ``offset``, ``cursor``."""
        return self._req("GET", "/v1/audit-events", params=_query(filters))

    # ── Evidence ────────────────────────────────────────────────────────────

    def verify_evidence_bundle(self, bundle_id: str) -> dict:
        """Verify the evidence of one execution; ``bundle_id`` is its execution ID."""
        return self._req("GET", f"/v1/evidence/executions/{_seg(bundle_id)}/verify")

    def get_evidence_bundle(self, bundle_id: str) -> dict:
        """Evidence of one execution; ``bundle_id`` is its execution ID."""
        return self._req("GET", f"/v1/evidence/executions/{_seg(bundle_id)}")

    # ── Webhooks ────────────────────────────────────────────────────────────

    def create_webhook(self, url: str, events: List[str], **kwargs: Any) -> dict:
        return self._req("POST", "/v1/webhooks", json={"url": url, "events": events, **kwargs})

    def list_webhooks(self) -> ResultPage:
        return _page(self._req("GET", "/v1/webhooks"))

    def get_webhook(self, webhook_id: str) -> dict:
        return self._req("GET", f"/v1/webhooks/{_seg(webhook_id)}")

    def delete_webhook(self, webhook_id: str) -> None:
        self._req("DELETE", f"/v1/webhooks/{_seg(webhook_id)}", repeatable=True)

    # ── Policy ──────────────────────────────────────────────────────────────

    def list_policy_requirements(self, **filters: Any) -> Any:
        """Deprecated: the API can evaluate policy requirements but not list them."""
        _warn_no_endpoint("list_policy_requirements", "the API only evaluates them")
        return self._req("GET", "/v1/policy-requirements", params=_query(filters))

    # ── API Keys ────────────────────────────────────────────────────────────

    def create_api_key(self, name: str, scopes: Optional[List[str]] = None, workspace_id: Optional[str] = None, expires_at: Optional[str] = None, subject_id: Optional[str] = None) -> dict:
        """Create an API key. Only a key with a ``subject_id`` can ``exercise()``."""
        return self._req(
            "POST", "/v1/api-keys", json=_api_key_body(name, scopes, expires_at, subject_id),
            workspace_id=workspace_id,
        )

    def list_api_keys(self) -> list:
        return self._req("GET", "/v1/api-keys")

    def revoke_api_key(self, key_id: str) -> dict:
        return self._req("DELETE", f"/v1/api-keys/{_seg(key_id)}")

    # ── Admin (operators) ────────────────────────────────────────────────────

    def list_operators(self) -> list:
        return self._req("GET", "/v1/admin/operators")

    def create_operator(self, name: str, role: str, tenant_id: str) -> dict:
        return self._req("POST", "/v1/admin/operators", json={"name": name, "role": role, "tenantId": tenant_id})

    def revoke_operator(self, operator_id: str) -> dict:
        return self._req("POST", f"/v1/admin/operators/{_seg(operator_id)}/revoke")

    # ── Health ───────────────────────────────────────────────────────────────

    def health(self) -> dict:
        return self._req("GET", "/health")

    def admin_health(self) -> dict:
        """Needs the static admin token as ``token``; a JWT is refused."""
        return self._req("GET", "/admin/health")


class AsyncGrantLayerClient(_ClientState):
    """Async HTTP client for the GrantLayer API, with the methods of the sync one.

    Usage::

        async with AsyncGrantLayerClient(base_url="https://…", token="…") as client:
            grants = await client.list_grants()
    """

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        timeout: float = 10.0,
        max_retries: int = 3,
        _workspace_id: Optional[str] = None,
    ) -> None:
        super().__init__(base_url, token, timeout, max_retries, _workspace_id)
        self._client: Optional[httpx.AsyncClient] = None

    def with_workspace(self, workspace_id: str) -> "AsyncGrantLayerClient":
        """Return a new client scoped to the given workspace_id."""
        clone = AsyncGrantLayerClient(
            base_url=self._base_url,
            token=self._token,
            timeout=self._timeout,
            max_retries=self._max_retries,
            _workspace_id=workspace_id,
        )
        self._copy_login_to(clone)
        return clone

    async def __aenter__(self) -> "AsyncGrantLayerClient":
        self._client = httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout)
        return self

    async def __aexit__(self, *_: Any) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _send(self, method: str, path: str, *, json: Any, params: Any, headers: Dict[str, str], repeatable: bool) -> Any:
        assert self._client is not None, "Use as async context manager"
        try:
            response = await self._client.request(
                method, path, json=json, params=params, headers=headers
            )
        except httpx.RequestError as exc:
            raise _transport_error(exc, repeatable) from exc
        return _parse_response(response)

    async def _req(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Optional[Dict[str, Any]] = None,
        workspace_id: Optional[str] = None,
        repeatable: Optional[bool] = None,
        resend_after_login: bool = True,
    ) -> Any:
        if repeatable is None:
            repeatable = method == "GET"
        if path != _TOKEN_PATH and self._token_is_old():
            await self.authenticate(self._operator_id, self._operator_secret)  # type: ignore[arg-type]
        attempt = 1
        while True:
            try:
                return await self._send(
                    method, path, json=json, params=params,
                    headers=self._headers(workspace_id), repeatable=repeatable,
                )
            except GrantLayerAuthError as exc:
                if exc.status_code != 401 or not resend_after_login or not self._can_login():
                    raise
                resend_after_login = False
                try:
                    await self.authenticate(self._operator_id, self._operator_secret)  # type: ignore[arg-type]
                except GrantLayerError as login_error:
                    raise exc from login_error
            except (GrantLayerConnectionError, GrantLayerRateLimitError, GrantLayerServerError) as exc:
                wait = _retry_wait(exc, attempt, self._max_retries) if repeatable else None
                if wait is None:
                    raise
                await asyncio.sleep(wait)
                attempt += 1

    # ── Auth ───────────────────────────────────────────────────────────────

    async def authenticate(self, operator_id: str, secret: str) -> str:
        """Exchange credentials for a JWT, which the client keeps and renews."""
        data = await self._req(
            "POST", _TOKEN_PATH, json={"operator_id": operator_id, "secret": secret},
            repeatable=True, resend_after_login=False,
        )
        return self._remember_login(operator_id, secret, data)

    # ── Exercise ───────────────────────────────────────────────────────────

    async def exercise(self, **kwargs: Any) -> dict:
        """Ask whether the subject may act now, and record the decision.

        Takes the API fields: ``subjectId``, ``role``, ``action``, ``resource``
        and optionally ``challengeId``, ``attemptedFeeLovelace``,
        ``walletBalanceLovelace``. Returns the decision if it is "allowed" and
        raises ``GrantLayerDeniedError`` (with ``.decision``) otherwise.

        An allowed exercise can use up the grant, so the request is never sent
        twice. After a ``GrantLayerConnectionError`` the outcome is unknown:
        look it up with ``list_executions()`` before trying again.
        """
        return await self._req(
            "POST", "/v1/exercise", json=kwargs, repeatable=False, resend_after_login=False
        )

    # ── Grants ─────────────────────────────────────────────────────────────

    async def create_grant(self, **kwargs: Any) -> dict:
        return await self._req("POST", "/v1/grants", json=kwargs)

    async def get_grant(self, grant_id: str) -> dict:
        return await self._req("GET", f"/v1/grants/{_seg(grant_id)}")

    async def list_grants(self, **filters: Any) -> ResultPage:
        """One page of grants. Filters: ``limit``, ``offset`` or ``cursor``."""
        return _page(await self._req("GET", "/v1/grants", params=_grant_query(filters)))

    async def revoke_grant(self, grant_id: str, reason: str = "") -> dict:
        return await self._req("POST", f"/v1/grants/{_seg(grant_id)}/revoke", json={"reason": reason})

    async def bulk_update_grants(self, grant_ids: List[str], **update: Any) -> dict:
        return await self._req("POST", "/v1/grants/bulk-update", json={"grantIds": grant_ids, **update})

    # ── Grant Requests ─────────────────────────────────────────────────────

    async def create_grant_request(self, **kwargs: Any) -> dict:
        return await self._req("POST", "/v1/grant-requests", json=kwargs)

    async def get_grant_request(self, request_id: str) -> dict:
        return await self._req("GET", f"/v1/grant-requests/{_seg(request_id)}")

    async def list_grant_requests(self, **filters: Any) -> Any:
        """One page as the API returns it. Filters: ``status``, ``limit``, ``offset``."""
        return await self._req("GET", "/v1/grant-requests", params=_query(filters))

    async def approve_grant_request(self, request_id: str, reason: str = "") -> dict:
        """Approve a request. The API does not store ``reason`` for approvals."""
        return await self._req("POST", f"/v1/grant-requests/{_seg(request_id)}/approve", json={"reason": reason})

    async def deny_grant_request(self, request_id: str, reason: str = "") -> dict:
        """Deny a request. The API refuses an empty ``reason``."""
        return await self._req("POST", f"/v1/grant-requests/{_seg(request_id)}/deny", json={"reason": reason})

    async def bulk_approve_grant_requests(self, request_ids: List[str], reason: str = "") -> dict:
        return await self._req("POST", "/v1/grant-requests/bulk-approve", json={"requestIds": request_ids, "reason": reason})

    async def bulk_reject_grant_requests(self, request_ids: List[str], reason: str = "") -> dict:
        return await self._req("POST", "/v1/grant-requests/bulk-reject", json={"requestIds": request_ids, "reason": reason})

    # ── Grant Executions ────────────────────────────────────────────────────

    async def create_execution(self, **kwargs: Any) -> dict:
        """Deprecated: executions are recorded by ``exercise()``."""
        _warn_no_endpoint("create_execution", "executions are recorded by exercise()")
        return await self._req("POST", "/v1/grant-executions", json=kwargs)

    async def get_execution(self, execution_id: str) -> dict:
        return await self._req("GET", f"/v1/grant-executions/{_seg(execution_id)}")

    async def list_executions(self, **filters: Any) -> ResultPage:
        """One page. Filters: ``grantId``, ``operatorId``, ``limit``, ``offset``."""
        return _page(await self._req("GET", "/v1/grant-executions", params=_query(filters)))

    # ── Audit Events ────────────────────────────────────────────────────────

    async def get_audit_log(self, **filters: Any) -> Any:
        """One page as the API returns it. Filters: ``limit``, ``offset``, ``cursor``."""
        return await self._req("GET", "/v1/audit-events", params=_query(filters))

    # ── Evidence ────────────────────────────────────────────────────────────

    async def verify_evidence_bundle(self, bundle_id: str) -> dict:
        """Verify the evidence of one execution; ``bundle_id`` is its execution ID."""
        return await self._req("GET", f"/v1/evidence/executions/{_seg(bundle_id)}/verify")

    async def get_evidence_bundle(self, bundle_id: str) -> dict:
        """Evidence of one execution; ``bundle_id`` is its execution ID."""
        return await self._req("GET", f"/v1/evidence/executions/{_seg(bundle_id)}")

    # ── Webhooks ────────────────────────────────────────────────────────────

    async def create_webhook(self, url: str, events: List[str], **kwargs: Any) -> dict:
        return await self._req("POST", "/v1/webhooks", json={"url": url, "events": events, **kwargs})

    async def list_webhooks(self) -> ResultPage:
        return _page(await self._req("GET", "/v1/webhooks"))

    async def get_webhook(self, webhook_id: str) -> dict:
        return await self._req("GET", f"/v1/webhooks/{_seg(webhook_id)}")

    async def delete_webhook(self, webhook_id: str) -> None:
        await self._req("DELETE", f"/v1/webhooks/{_seg(webhook_id)}", repeatable=True)

    # ── Policy ──────────────────────────────────────────────────────────────

    async def list_policy_requirements(self, **filters: Any) -> Any:
        """Deprecated: the API can evaluate policy requirements but not list them."""
        _warn_no_endpoint("list_policy_requirements", "the API only evaluates them")
        return await self._req("GET", "/v1/policy-requirements", params=_query(filters))

    # ── API Keys ────────────────────────────────────────────────────────────

    async def create_api_key(self, name: str, scopes: Optional[List[str]] = None, workspace_id: Optional[str] = None, expires_at: Optional[str] = None, subject_id: Optional[str] = None) -> dict:
        """Create an API key. Only a key with a ``subject_id`` can ``exercise()``."""
        return await self._req(
            "POST", "/v1/api-keys", json=_api_key_body(name, scopes, expires_at, subject_id),
            workspace_id=workspace_id,
        )

    async def list_api_keys(self) -> list:
        return await self._req("GET", "/v1/api-keys")

    async def revoke_api_key(self, key_id: str) -> dict:
        return await self._req("DELETE", f"/v1/api-keys/{_seg(key_id)}")

    # ── Admin (operators) ────────────────────────────────────────────────────

    async def list_operators(self) -> list:
        return await self._req("GET", "/v1/admin/operators")

    async def create_operator(self, name: str, role: str, tenant_id: str) -> dict:
        return await self._req("POST", "/v1/admin/operators", json={"name": name, "role": role, "tenantId": tenant_id})

    async def revoke_operator(self, operator_id: str) -> dict:
        return await self._req("POST", f"/v1/admin/operators/{_seg(operator_id)}/revoke")

    # ── Health ───────────────────────────────────────────────────────────────

    async def health(self) -> dict:
        return await self._req("GET", "/health")

    async def admin_health(self) -> dict:
        """Needs the static admin token as ``token``; a JWT is refused."""
        return await self._req("GET", "/admin/health")
