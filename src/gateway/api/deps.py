"""FastAPI dependencies: app state, authentication and scope checks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from gateway.api.errors import ProblemError
from gateway.core.authn import Principal
from gateway.obs.context import team_var
from gateway.state import AppState

bearer = HTTPBearer(auto_error=False, description="API key (lgw_...) or JWT from /v1/auth/token")


def get_state(request: Request) -> AppState:
    """Return the AppState attached to the app at startup."""
    state: AppState = request.app.state.gw
    return state


async def get_principal(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> Principal:
    """Authenticate the caller from ``Authorization: Bearer`` or ``X-API-Key``."""
    credential = creds.credentials if creds else request.headers.get("x-api-key")
    if not credential:
        raise ProblemError(
            401,
            "unauthorized",
            "Authentication required",
            "Send Authorization: Bearer <api key or token>.",
            {"WWW-Authenticate": "Bearer"},
        )
    principal = await get_state(request).auth.authenticate(credential)
    team_var.set(principal.team.name)
    request.state.principal = principal
    return principal


def require_scope(scope: str) -> Callable[..., Awaitable[Principal]]:
    """Dependency factory: the caller must hold ``scope`` (least privilege)."""

    async def _dep(principal: Principal = Depends(get_principal)) -> Principal:
        if not principal.has_scope(scope):
            raise ProblemError(
                403, "insufficient-scope", "Forbidden", f"This operation needs the '{scope}' scope."
            )
        return principal

    return _dep
