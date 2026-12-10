"""Authentication: turns an API key or JWT into a Principal, with short in-process caches."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import jwt
from sqlalchemy import select

from gateway.api.errors import ProblemError
from gateway.config import Settings
from gateway.core.keys import decode_jwt, hash_api_key, key_prefix, verify_api_key
from gateway.db.models import ApiKey, Team
from gateway.db.session import Database

CACHE_SECONDS = 30.0


@dataclass(frozen=True)
class TeamInfo:
    """A read-only snapshot of a team's settings."""

    id: str
    name: str
    scopes: frozenset[str]
    rpm: int
    tokens_per_day: int
    spend_per_day_usd: float
    allowed_aliases: frozenset[str]
    allow_live: bool
    guardrail_policy: str
    active: bool

    def can_use_alias(self, alias: str) -> bool:
        """True if the team may call this model alias."""
        return "*" in self.allowed_aliases or alias in self.allowed_aliases


@dataclass(frozen=True)
class Principal:
    """The authenticated caller of one request."""

    team: TeamInfo
    scopes: frozenset[str]
    key_prefix: str
    method: str = "api_key"
    extra: dict[str, str] = field(default_factory=dict)

    def has_scope(self, scope: str) -> bool:
        """True if the caller holds the scope."""
        return scope in self.scopes


@dataclass
class _KeyEntry:
    team_id: str
    scopes: frozenset[str]
    key_hash: str
    expires_at: datetime | None
    revoked: bool
    loaded_at: float


def _unauthorized(detail: str) -> ProblemError:
    return ProblemError(
        401, "unauthorized", "Authentication required", detail, {"WWW-Authenticate": "Bearer"}
    )


def team_info_from_row(team: Team) -> TeamInfo:
    """Convert a Team row into an immutable TeamInfo."""
    return TeamInfo(
        id=team.id,
        name=team.name,
        scopes=frozenset(team.scopes),
        rpm=team.rpm,
        tokens_per_day=team.tokens_per_day,
        spend_per_day_usd=team.spend_per_day_usd,
        allowed_aliases=frozenset(team.allowed_aliases),
        allow_live=team.allow_live,
        guardrail_policy=team.guardrail_policy,
        active=team.active,
    )


class Authenticator:
    """Validates API keys and JWTs. Revocations take effect within CACHE_SECONDS."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._keys: dict[str, _KeyEntry] = {}
        self._teams: dict[str, tuple[TeamInfo, float]] = {}

    def invalidate(self) -> None:
        """Drop all cached keys and teams (called after admin changes)."""
        self._keys.clear()
        self._teams.clear()

    async def get_team(self, team_id: str) -> TeamInfo:
        """Return a team snapshot, cached for CACHE_SECONDS."""
        cached = self._teams.get(team_id)
        if cached and time.monotonic() - cached[1] < CACHE_SECONDS:
            return cached[0]
        async with self.db.session() as s:
            team = await s.get(Team, team_id)
        if team is None:
            raise _unauthorized("team not found")
        info = team_info_from_row(team)
        self._teams[team_id] = (info, time.monotonic())
        return info

    async def _load_key(self, prefix: str) -> _KeyEntry | None:
        cached = self._keys.get(prefix)
        if cached and time.monotonic() - cached.loaded_at < CACHE_SECONDS:
            return cached
        async with self.db.session() as s:
            row = (
                await s.execute(select(ApiKey).where(ApiKey.prefix == prefix))
            ).scalar_one_or_none()
        if row is None:
            self._keys.pop(prefix, None)
            return None
        expires = row.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        entry = _KeyEntry(
            team_id=row.team_id,
            scopes=frozenset(row.scopes),
            key_hash=row.key_hash,
            expires_at=expires,
            revoked=row.revoked_at is not None,
            loaded_at=time.monotonic(),
        )
        self._keys[prefix] = entry
        return entry

    def _check_key_usable(self, entry: _KeyEntry | None) -> _KeyEntry:
        if entry is None or entry.revoked:
            raise _unauthorized("invalid or revoked API key")
        if entry.expires_at is not None and entry.expires_at <= datetime.now(UTC):
            raise _unauthorized("API key expired")
        return entry

    async def authenticate_api_key(self, key: str) -> Principal:
        """Verify a raw API key and return the Principal."""
        prefix = key_prefix(key)
        if prefix is None:
            raise _unauthorized("malformed API key")
        entry = self._check_key_usable(await self._load_key(prefix))
        if not verify_api_key(key, entry.key_hash):
            raise _unauthorized("invalid or revoked API key")
        team = await self.get_team(entry.team_id)
        if not team.active:
            raise _unauthorized("team is disabled")
        return Principal(team=team, scopes=entry.scopes & team.scopes, key_prefix=prefix)

    async def authenticate_jwt(self, token: str) -> Principal:
        """Verify an access token and return the Principal. The issuing key must still be valid."""
        try:
            claims = decode_jwt(
                token,
                secret=self.settings.jwt_secret.get_secret_value(),
                issuer=self.settings.jwt_issuer,
                audience=self.settings.jwt_audience,
            )
        except jwt.ExpiredSignatureError as exc:
            raise _unauthorized("token expired") from exc
        except jwt.PyJWTError as exc:
            raise _unauthorized("invalid token") from exc
        entry = self._check_key_usable(await self._load_key(str(claims["kid"])))
        team = await self.get_team(str(claims["sub"]))
        if not team.active or entry.team_id != team.id:
            raise _unauthorized("invalid token")
        scopes = frozenset(str(claims["scope"]).split()) & entry.scopes & team.scopes
        return Principal(team=team, scopes=scopes, key_prefix=str(claims["kid"]), method="jwt")

    async def authenticate(self, credential: str) -> Principal:
        """Accept either an API key (lgw_...) or a JWT."""
        if credential.startswith("lgw_"):
            return await self.authenticate_api_key(credential)
        return await self.authenticate_jwt(credential)

    @staticmethod
    def fingerprint(key: str) -> str:
        """Short non-reversible fingerprint for logs (never log the key itself)."""
        return hash_api_key(key)[:12]
