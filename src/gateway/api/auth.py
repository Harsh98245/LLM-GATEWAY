"""POST /v1/auth/token: exchange an API key for a short-lived, scoped JWT.

The request uses OAuth2 client-credentials field names, sent as JSON.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from gateway.api.deps import get_state
from gateway.api.errors import ProblemError
from gateway.core.keys import issue_jwt, key_prefix
from gateway.state import AppState

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class TokenRequest(BaseModel):
    """OAuth2 client-credentials fields, sent as JSON."""

    grant_type: Literal["client_credentials"] = "client_credentials"
    client_id: str = Field(description="The key prefix, e.g. lgw_1a2b3c4d", max_length=32)
    client_secret: str = Field(description="The full API key", max_length=128)
    scope: str | None = Field(
        default=None,
        description="Space-separated scopes to request; defaults to all scopes of the key",
        max_length=200,
    )


class TokenResponse(BaseModel):
    """An access token for the Authorization header."""

    access_token: str
    token_type: Literal["Bearer"] = "Bearer"  # noqa: S105 - not a secret
    expires_in: int
    scope: str


@router.post("/token", response_model=TokenResponse)
async def issue_token(body: TokenRequest, state: AppState = Depends(get_state)) -> TokenResponse:
    """Verify the API key and issue a JWT limited to the requested scopes."""
    if key_prefix(body.client_secret) != body.client_id:
        raise ProblemError(401, "invalid-client", "Invalid client credentials")
    principal = await state.auth.authenticate_api_key(body.client_secret)
    requested = set(body.scope.split()) if body.scope else set(principal.scopes)
    if not requested <= principal.scopes:
        missing = ", ".join(sorted(requested - principal.scopes))
        raise ProblemError(403, "invalid-scope", "Scope not allowed for this key", missing)
    token, ttl = issue_jwt(
        secret=state.settings.jwt_secret.get_secret_value(),
        issuer=state.settings.jwt_issuer,
        audience=state.settings.jwt_audience,
        ttl_seconds=state.settings.jwt_ttl_seconds,
        team_id=principal.team.id,
        team_name=principal.team.name,
        scopes=sorted(requested),
        kid=principal.key_prefix,
    )
    return TokenResponse(access_token=token, expires_in=ttl, scope=" ".join(sorted(requested)))
