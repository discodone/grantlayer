"""GrantLayer SDK exceptions."""

from __future__ import annotations

from typing import Any, Optional


class GrantLayerError(Exception):
    """Base exception for all GrantLayer SDK errors."""


class GrantLayerHTTPError(GrantLayerError):
    """Raised when the server returns a non-2xx response.

    ``detail`` is the body as received. ``error_code`` and ``reason`` are the
    API's ``errorCode`` and ``reason``, or None if the body has none.
    """

    def __init__(self, status_code: int, detail: Any = None) -> None:
        self.status_code = status_code
        self.detail = detail
        # Some answers carry the error object itself, others wrap it in "detail".
        body = detail
        if isinstance(body, dict) and isinstance(body.get("detail"), dict):
            body = body["detail"]
        if not isinstance(body, dict):
            body = {}
        self.error_code: Optional[str] = body.get("errorCode") or body.get("reasonCode")
        self.reason: Optional[str] = body.get("reason")
        msg = f"HTTP {status_code}"
        if "error" in body:
            msg = f"HTTP {status_code}: {body['error']}"
        elif self.reason:
            msg = f"HTTP {status_code}: {self.reason}"
        elif detail:
            msg = f"HTTP {status_code}: {detail}"
        super().__init__(msg)


class GrantLayerAuthError(GrantLayerHTTPError):
    """Raised on 401/403 responses."""


class GrantLayerDeniedError(GrantLayerAuthError):
    """Raised by ``exercise()`` when the recorded decision is not "allowed"."""

    @property
    def decision(self) -> dict:
        """The decision record, including ``executionId`` and ``reasonCode``."""
        return self.detail


class GrantLayerNotFoundError(GrantLayerHTTPError):
    """Raised on 404 responses."""


class GrantLayerValidationError(GrantLayerHTTPError):
    """Raised on 400/422 responses."""


class GrantLayerRateLimitError(GrantLayerHTTPError):
    """Raised on 429 Too Many Requests."""

    def __init__(self, status_code: int, detail: Any = None, retry_after: int = 60) -> None:
        self.retry_after = retry_after
        # What the server asked for; None if it sent no usable Retry-After header.
        self.server_wait: Optional[int] = None
        super().__init__(status_code, detail)


class GrantLayerServerError(GrantLayerHTTPError):
    """Raised on 5xx responses."""


class GrantLayerResponseError(GrantLayerError):
    """Raised when a successful response is not the JSON the API promises."""


class GrantLayerConnectionError(GrantLayerError):
    """Raised when no response arrived: connection refused, lost or timed out."""


class GrantLayerTimeoutError(GrantLayerConnectionError):
    """Raised when the server did not answer within ``timeout`` seconds."""
