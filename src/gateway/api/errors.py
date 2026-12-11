"""RFC 9457 problem+json errors and the exception handlers that produce them."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from gateway.obs.context import request_id_var

PROBLEM_TYPE_PREFIX = "urn:llm-gateway:problem:"
PROBLEM_MEDIA_TYPE = "application/problem+json"
logger = logging.getLogger("gateway.errors")


class Problem(BaseModel):
    """The problem+json body every error response uses (extra members allowed)."""

    model_config = ConfigDict(extra="allow")
    type: str
    title: str
    status: int
    request_id: str
    detail: str | None = None
    instance: str | None = None


_ERROR_DESCRIPTIONS = {
    400: "Invalid request, or refused by an input guardrail (input-blocked)",
    401: "Missing, invalid, expired or revoked credentials",
    403: "Missing scope, model not allowed for the team, or live providers disabled",
    404: "Unknown model alias, prompt, request or resource",
    409: "Conflict (immutable prompt version, idempotent request in progress)",
    413: "Request body too large",
    422: "Validation error, or output refused by a guardrail (output-blocked)",
    429: "Rate limit, daily token quota or spend cap reached (see Retry-After)",
    502: "Provider error or invalid model output (output-invalid)",
    503: "Providers unavailable, limits store unavailable or guardrail unavailable",
}

PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: {"model": Problem, "description": desc, "content": {PROBLEM_MEDIA_TYPE: {}}}
    for status, desc in _ERROR_DESCRIPTIONS.items()
}


class ProblemError(Exception):
    """An error that is returned to the client as application/problem+json.

    Example: ``raise ProblemError(429, "rate-limited", "Too many requests",
    headers={"Retry-After": "3"})``.
    """

    def __init__(
        self,
        status: int,
        slug: str,
        title: str,
        detail: str | None = None,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(detail or title)
        self.status = status
        self.slug = slug
        self.title = title
        self.detail = detail
        self.headers = headers or {}
        self.extra = extra

    def to_dict(self, instance: str | None = None) -> dict[str, Any]:
        """Return the problem document as a dict."""
        body: dict[str, Any] = {
            "type": PROBLEM_TYPE_PREFIX + self.slug,
            "title": self.title,
            "status": self.status,
            "request_id": request_id_var.get(),
        }
        if self.detail:
            body["detail"] = self.detail
        if instance:
            body["instance"] = instance
        body.update(self.extra)
        return body


def problem_response(exc: ProblemError, instance: str | None = None) -> JSONResponse:
    """Render a ProblemError as a JSON response with the problem media type."""
    headers = dict(exc.headers)
    headers.setdefault("X-Request-ID", request_id_var.get())
    return JSONResponse(
        exc.to_dict(instance),
        status_code=exc.status,
        headers=headers,
        media_type=PROBLEM_MEDIA_TYPE,
    )


_STATUS_SLUGS = {
    400: ("bad-request", "Bad request"),
    401: ("unauthorized", "Authentication required"),
    403: ("forbidden", "Forbidden"),
    404: ("not-found", "Not found"),
    405: ("method-not-allowed", "Method not allowed"),
    409: ("conflict", "Conflict"),
    413: ("payload-too-large", "Request body too large"),
    415: ("unsupported-media-type", "Unsupported media type"),
    422: ("validation-error", "Request validation failed"),
    429: ("rate-limited", "Too many requests"),
}


def install_error_handlers(app: FastAPI) -> None:
    """Register handlers so every error leaves the API as problem+json."""

    async def _problem(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, ProblemError)
        return problem_response(exc, request.url.path)

    async def _http(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, StarletteHTTPException)
        slug, title = _STATUS_SLUGS.get(exc.status_code, ("http-error", "HTTP error"))
        detail = exc.detail if isinstance(exc.detail, str) and exc.detail != title else None
        headers = dict(exc.headers) if exc.headers else None
        return problem_response(
            ProblemError(exc.status_code, slug, title, detail, headers), request.url.path
        )

    async def _validation(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestValidationError)
        errors = [
            {
                "loc": [str(p) for p in e.get("loc", [])],
                "msg": e.get("msg", ""),
                "type": e.get("type"),
            }
            for e in exc.errors()
        ]
        return problem_response(
            ProblemError(422, "validation-error", "Request validation failed", errors=errors),
            request.url.path,
        )

    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error", extra={"path": request.url.path})
        return problem_response(
            ProblemError(500, "internal-error", "Internal server error"), request.url.path
        )

    app.add_exception_handler(ProblemError, _problem)
    app.add_exception_handler(StarletteHTTPException, _http)
    app.add_exception_handler(RequestValidationError, _validation)
    app.add_exception_handler(Exception, _unhandled)
