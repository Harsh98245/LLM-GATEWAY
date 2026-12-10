"""Admin routes (scope: admin): teams, API keys, providers and the audit log.

Prompt-registry admin routes live in ``gateway.api.admin_prompts``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from gateway.api.deps import get_state, require_scope
from gateway.api.errors import ProblemError
from gateway.core.audit import record_audit
from gateway.core.authn import Principal
from gateway.core.keys import generate_api_key, hash_api_key
from gateway.db.models import ApiKey, AuditLog, Team
from gateway.state import AppState

router = APIRouter(prefix="/v1/admin", tags=["admin"])
admin_only = require_scope("admin")
Scope = Literal["chat", "embed", "eval", "admin"]


class TeamIn(BaseModel):
    """Fields for creating a team."""

    name: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    description: str = Field(default="", max_length=500)
    scopes: list[Scope] = Field(default=["chat", "embed"])
    rpm: int = Field(default=60, ge=1, le=1_000_000)
    tokens_per_day: int = Field(default=100_000, ge=0)
    spend_per_day_usd: float = Field(default=1.0, ge=0)
    allowed_aliases: list[str] = Field(default_factory=lambda: ["chat-default"])
    allow_live: bool = False
    guardrail_policy: str = "default"


class TeamPatch(BaseModel):
    """Fields that may be changed on a team. Omitted fields stay as they are."""

    description: str | None = Field(default=None, max_length=500)
    rpm: int | None = Field(default=None, ge=1, le=1_000_000)
    tokens_per_day: int | None = Field(default=None, ge=0)
    spend_per_day_usd: float | None = Field(default=None, ge=0)
    allowed_aliases: list[str] | None = None
    allow_live: bool | None = None
    guardrail_policy: str | None = None
    active: bool | None = None


class TeamOut(BaseModel):
    """A team as returned by the admin API."""

    id: str
    name: str
    description: str
    scopes: list[str]
    rpm: int
    tokens_per_day: int
    spend_per_day_usd: float
    allowed_aliases: list[str]
    allow_live: bool
    guardrail_policy: str
    active: bool


class KeyIn(BaseModel):
    """Fields for creating an API key."""

    name: str = Field(default="", max_length=100)
    scopes: list[Scope] | None = Field(default=None, description="Defaults to the team's scopes")
    expires_in_days: int | None = Field(default=90, ge=1, le=730)


class KeyOut(BaseModel):
    """Key metadata. The secret is never returned except once at creation."""

    id: str
    team_id: str
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    rotated_from: str | None


class KeyCreated(KeyOut):
    """Returned once when a key is created or rotated. Store ``api_key`` now; it is not kept."""

    api_key: str


class RotateIn(BaseModel):
    """Rotation options."""

    grace_hours: int = Field(default=24, ge=0, le=168)


class AuditOut(BaseModel):
    """One audit log row."""

    id: int
    actor: str
    action: str
    target: str
    detail: dict[str, object]
    created_at: datetime


def _team_out(t: Team) -> TeamOut:
    return TeamOut(
        id=t.id,
        name=t.name,
        description=t.description,
        scopes=list(t.scopes),
        rpm=t.rpm,
        tokens_per_day=t.tokens_per_day,
        spend_per_day_usd=t.spend_per_day_usd,
        allowed_aliases=list(t.allowed_aliases),
        allow_live=t.allow_live,
        guardrail_policy=t.guardrail_policy,
        active=t.active,
    )


def _key_out(k: ApiKey) -> KeyOut:
    return KeyOut(
        id=k.id,
        team_id=k.team_id,
        name=k.name,
        prefix=k.prefix,
        scopes=list(k.scopes),
        created_at=k.created_at,
        expires_at=k.expires_at,
        revoked_at=k.revoked_at,
        rotated_from=k.rotated_from,
    )


def _validate_team_refs(state: AppState, aliases: list[str] | None, policy: str | None) -> None:
    for alias in aliases or []:
        if alias != "*" and alias not in state.config.models.aliases:
            raise ProblemError(422, "unknown-alias", "Unknown model alias", alias)
    if policy is not None and policy not in state.config.guardrails.policies:
        raise ProblemError(422, "unknown-policy", "Unknown guardrail policy", policy)


@router.get("/teams", response_model=list[TeamOut])
async def list_teams(
    _: Principal = Depends(admin_only), state: AppState = Depends(get_state)
) -> list[TeamOut]:
    """List every team."""
    async with state.db.session() as s:
        teams = (await s.execute(select(Team).order_by(Team.name))).scalars().all()
    return [_team_out(t) for t in teams]


@router.post("/teams", response_model=TeamOut, status_code=201)
async def create_team(
    body: TeamIn, principal: Principal = Depends(admin_only), state: AppState = Depends(get_state)
) -> TeamOut:
    """Create a team."""
    _validate_team_refs(state, body.allowed_aliases, body.guardrail_policy)
    team = Team(**body.model_dump())
    async with state.db.session() as s:
        s.add(team)
        record_audit(s, principal.key_prefix, "team.create", team.name, body.model_dump())
        try:
            await s.commit()
        except IntegrityError as exc:
            raise ProblemError(409, "conflict", "Team already exists", body.name) from exc
    return _team_out(team)


@router.patch("/teams/{team_id}", response_model=TeamOut)
async def update_team(
    team_id: str,
    body: TeamPatch,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> TeamOut:
    """Change a team's limits, aliases, policy or active flag."""
    changes = body.model_dump(exclude_none=True)
    _validate_team_refs(state, changes.get("allowed_aliases"), changes.get("guardrail_policy"))
    async with state.db.session() as s:
        team = await s.get(Team, team_id)
        if team is None:
            raise ProblemError(404, "not-found", "Team not found")
        for field, value in changes.items():
            setattr(team, field, value)
        record_audit(s, principal.key_prefix, "team.update", team.name, changes)
        await s.commit()
    state.auth.invalidate()
    return _team_out(team)


@router.get("/teams/{team_id}/keys", response_model=list[KeyOut])
async def list_keys(
    team_id: str, _: Principal = Depends(admin_only), state: AppState = Depends(get_state)
) -> list[KeyOut]:
    """List a team's keys (prefixes only, never secrets)."""
    async with state.db.session() as s:
        keys = (
            (
                await s.execute(
                    select(ApiKey).where(ApiKey.team_id == team_id).order_by(ApiKey.created_at)
                )
            )
            .scalars()
            .all()
        )
    return [_key_out(k) for k in keys]


def _new_key(
    team: Team,
    name: str,
    scopes: list[str],
    expires_in_days: int | None,
    rotated_from: str | None = None,
) -> tuple[ApiKey, str]:
    full, prefix = generate_api_key()
    expires = datetime.now(UTC) + timedelta(days=expires_in_days) if expires_in_days else None
    row = ApiKey(
        team_id=team.id,
        name=name,
        prefix=prefix,
        key_hash=hash_api_key(full),
        scopes=scopes,
        expires_at=expires,
        rotated_from=rotated_from,
    )
    return row, full


@router.post("/teams/{team_id}/keys", response_model=KeyCreated, status_code=201)
async def create_key(
    team_id: str,
    body: KeyIn,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> KeyCreated:
    """Create an API key. The full key is returned once and only its hash is stored."""
    async with state.db.session() as s:
        team = await s.get(Team, team_id)
        if team is None:
            raise ProblemError(404, "not-found", "Team not found")
        scopes: list[str] = list(body.scopes) if body.scopes else list(team.scopes)
        if not set(scopes) <= set(team.scopes):
            raise ProblemError(422, "invalid-scope", "Key scopes must be a subset of team scopes")
        row, full = _new_key(team, body.name, scopes, body.expires_in_days)
        s.add(row)
        record_audit(s, principal.key_prefix, "key.create", row.prefix, {"team": team.name})
        await s.commit()
    return KeyCreated(**_key_out(row).model_dump(), api_key=full)


@router.post("/keys/{key_id}/rotate", response_model=KeyCreated, status_code=201)
async def rotate_key(
    key_id: str,
    body: RotateIn,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> KeyCreated:
    """Issue a replacement key; the old key keeps working for ``grace_hours`` then expires."""
    async with state.db.session() as s:
        old = await s.get(ApiKey, key_id)
        if old is None or old.revoked_at is not None:
            raise ProblemError(404, "not-found", "Key not found or revoked")
        team = await s.get(Team, old.team_id)
        assert team is not None
        row, full = _new_key(team, old.name, list(old.scopes), 90, rotated_from=old.id)
        old.expires_at = datetime.now(UTC) + timedelta(hours=body.grace_hours)
        s.add(row)
        record_audit(
            s,
            principal.key_prefix,
            "key.rotate",
            old.prefix,
            {"new_prefix": row.prefix, "grace_hours": body.grace_hours},
        )
        await s.commit()
    state.auth.invalidate()
    return KeyCreated(**_key_out(row).model_dump(), api_key=full)


@router.post("/keys/{key_id}/revoke", response_model=KeyOut)
async def revoke_key(
    key_id: str, principal: Principal = Depends(admin_only), state: AppState = Depends(get_state)
) -> KeyOut:
    """Revoke a key immediately in this process (other workers within 30 seconds)."""
    async with state.db.session() as s:
        key = await s.get(ApiKey, key_id)
        if key is None:
            raise ProblemError(404, "not-found", "Key not found")
        if key.revoked_at is None:
            key.revoked_at = datetime.now(UTC)
            record_audit(s, principal.key_prefix, "key.revoke", key.prefix)
            await s.commit()
    state.auth.invalidate()
    return _key_out(key)


@router.get("/audit", response_model=list[AuditOut])
async def list_audit(
    limit: int = Query(default=100, ge=1, le=1000),
    _: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> list[AuditOut]:
    """Most recent audit entries first."""
    async with state.db.session() as s:
        rows = (
            (await s.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))
            .scalars()
            .all()
        )
    return [
        AuditOut(
            id=r.id,
            actor=r.actor,
            action=r.action,
            target=r.target,
            detail=r.detail,
            created_at=r.created_at,
        )
        for r in rows
    ]


class ProviderStatus(BaseModel):
    """Health view of one provider."""

    name: str
    live: bool
    breaker_state: str
    down: bool | None = None
    error_rate: float | None = None
    latency_ms: int | None = None


class FaultsIn(BaseModel):
    """Simulated faults for a fake provider (dev and load tests only)."""

    down: bool | None = None
    error_rate: float | None = Field(default=None, ge=0, le=1)
    latency_ms: int | None = Field(default=None, ge=0, le=60_000)


def _provider_status(state: AppState, name: str) -> ProviderStatus:
    from gateway.providers.fake import FakeProvider

    provider = state.router.providers[name]
    status = ProviderStatus(
        name=name, live=provider.live, breaker_state=state.router.breakers.get(name).state
    )
    if isinstance(provider, FakeProvider):
        status.down = provider.down
        status.error_rate = provider.error_rate
        status.latency_ms = provider.latency_ms
    return status


@router.get("/providers", response_model=list[ProviderStatus])
async def list_providers(
    _: Principal = Depends(admin_only), state: AppState = Depends(get_state)
) -> list[ProviderStatus]:
    """Configured providers with circuit-breaker state (and simulated faults for fakes)."""
    return [_provider_status(state, name) for name in sorted(state.router.providers)]


@router.post("/providers/{name}/faults", response_model=ProviderStatus)
async def set_provider_faults(
    name: str,
    body: FaultsIn,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> ProviderStatus:
    """Turn simulated faults on or off. Only for fake providers, only if fault injection is on."""
    from gateway.providers.fake import FakeProvider

    provider = state.router.providers.get(name)
    if not state.settings.enable_fault_injection or not isinstance(provider, FakeProvider):
        raise ProblemError(404, "not-found", "No fault-injectable provider with that name")
    provider.set_faults(down=body.down, error_rate=body.error_rate, latency_ms=body.latency_ms)
    async with state.db.session() as s:
        record_audit(
            s, principal.key_prefix, "provider.faults", name, body.model_dump(exclude_none=True)
        )
        await s.commit()
    return _provider_status(state, name)
