"""Typed errors built from the gateway's problem+json responses (RFC 9457)."""

from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    """Any error response from the gateway.

    Attributes mirror the problem+json body: ``status``, ``slug`` (last part of ``type``),
    ``title``, ``detail`` and ``request_id``. ``body`` keeps the full parsed body.
    """

    def __init__(
        self,
        status: int,
        slug: str,
        title: str,
        detail: str | None = None,
        request_id: str | None = None,
        body: dict[str, Any] | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.status = status
        self.slug = slug
        self.title = title
        self.detail = detail
        self.request_id = request_id
        self.body = body or {}
        self.retry_after = retry_after
        msg = f"{status} {slug}: {title}"
        if detail:
            msg += f" ({detail})"
        if request_id:
            msg += f" [request_id={request_id}]"
        super().__init__(msg)


class AuthenticationError(GatewayError):
    """401: missing, invalid, expired or revoked credentials."""


class PermissionDeniedError(GatewayError):
    """403: the team or token lacks the scope or model access."""


class NotFoundError(GatewayError):
    """404: unknown model alias, prompt or resource."""


class InvalidRequestError(GatewayError):
    """400/409/413/422: the request was rejected (including guardrail blocks)."""


class RateLimitError(GatewayError):
    """429: rate limit, daily token quota or spend cap reached."""


class UpstreamError(GatewayError):
    """502/503/504: providers unavailable or failing."""


class ConnectionFailedError(GatewayError):
    """The gateway could not be reached (status 0)."""


_BY_STATUS: dict[int, type[GatewayError]] = {
    400: InvalidRequestError,
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: InvalidRequestError,
    413: InvalidRequestError,
    422: InvalidRequestError,
    429: RateLimitError,
    502: UpstreamError,
    503: UpstreamError,
    504: UpstreamError,
}


def error_from_response(
    status: int, body: Any, headers: dict[str, str] | None = None
) -> GatewayError:
    """Build the most specific error class for a status code and problem body."""
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    data: dict[str, Any] = body if isinstance(body, dict) else {}
    slug = str(data.get("type", "")).rsplit(":", 1)[-1] or f"http-{status}"
    retry_after: float | None = None
    if "retry-after" in headers:
        try:
            retry_after = float(headers["retry-after"])
        except ValueError:
            retry_after = None
    cls = _BY_STATUS.get(status, GatewayError)
    return cls(
        status=status,
        slug=slug,
        title=str(data.get("title", "Request failed")),
        detail=data.get("detail"),
        request_id=data.get("request_id") or headers.get("x-request-id"),
        body=data,
        retry_after=retry_after,
    )
