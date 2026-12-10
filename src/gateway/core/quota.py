"""Daily token quota and spend cap per team, enforced as a hard stop with reservations.

Before a provider call the gateway reserves the worst case (estimated input tokens plus
``max_tokens``, priced at the most expensive target of the alias). The reservation fails
if it would push the team over either daily limit. After the call the reservation is
settled to the real usage, or released if nothing was used. Counters live in Redis under
the current UTC date and expire after two days.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from gateway.api.errors import ProblemError
from gateway.core.authn import TeamInfo
from gateway.core.pricing import to_micro_usd
from gateway.obs import metrics

RESERVE_LUA = """
local used_tokens = tonumber(redis.call('GET', KEYS[1]) or '0')
local used_spend = tonumber(redis.call('GET', KEYS[2]) or '0')
local add_tokens = tonumber(ARGV[1])
local add_spend = tonumber(ARGV[3])
if used_tokens + add_tokens > tonumber(ARGV[2]) then
  return {0, 'tokens', used_tokens, used_spend}
end
if used_spend + add_spend > tonumber(ARGV[4]) then
  return {0, 'spend', used_tokens, used_spend}
end
redis.call('INCRBY', KEYS[1], add_tokens)
redis.call('INCRBY', KEYS[2], add_spend)
redis.call('EXPIRE', KEYS[1], ARGV[5])
redis.call('EXPIRE', KEYS[2], ARGV[5])
return {1, 'ok', used_tokens + add_tokens, used_spend + add_spend}
"""
TTL_SECONDS = 2 * 86400


@dataclass
class Reservation:
    """Tokens and micro-dollars held for one in-flight request."""

    team_id: str
    day: str
    tokens: int
    micro_usd: int
    settled: bool = False


@dataclass(frozen=True)
class QuotaStatus:
    """Today's usage against the limits."""

    tokens_used: int
    tokens_limit: int
    spend_used_usd: float
    spend_limit_usd: float


def seconds_until_utc_midnight(now: datetime) -> int:
    """Seconds left in the current UTC day (at least 1)."""
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


class QuotaManager:
    """Reserve, settle and release daily token and spend budgets."""

    def __init__(self, redis: Any, clock: Callable[[], float] = time.time) -> None:
        self.redis = redis
        self.clock = clock
        self._reserve = redis.register_script(RESERVE_LUA)

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC)

    @staticmethod
    def _keys(team_id: str, day: str) -> tuple[str, str]:
        return f"quota:{team_id}:{day}:tokens", f"quota:{team_id}:{day}:spend_micro"

    async def reserve(self, team: TeamInfo, tokens: int, usd: float) -> Reservation:
        """Hold budget or raise 429 problem+json if a daily limit would be exceeded."""
        now = self._now()
        day = now.strftime("%Y%m%d")
        micro = to_micro_usd(usd)
        ok, reason, _used_tokens, _used_spend = await self._reserve(
            keys=list(self._keys(team.id, day)),
            args=[
                tokens,
                team.tokens_per_day,
                micro,
                to_micro_usd(team.spend_per_day_usd),
                TTL_SECONDS,
            ],
        )
        if not int(ok):
            reason = reason.decode() if isinstance(reason, bytes) else str(reason)
            retry = str(seconds_until_utc_midnight(now))
            metrics.RATE_LIMITED.labels(team=team.name, reason=reason).inc()
            if reason == "tokens":
                raise ProblemError(
                    429,
                    "token-quota-exceeded",
                    "Daily token quota reached",
                    f"Team {team.name} may use {team.tokens_per_day} tokens per UTC day.",
                    {"Retry-After": retry},
                )
            raise ProblemError(
                429,
                "spend-cap-reached",
                "Daily spend cap reached",
                f"Team {team.name} has a hard cap of ${team.spend_per_day_usd:.2f} per UTC day.",
                {"Retry-After": retry},
            )
        return Reservation(team.id, day, tokens, micro)

    async def settle(self, res: Reservation, actual_tokens: int, actual_usd: float) -> None:
        """Replace the reserved amounts with what the request really used."""
        if res.settled:
            return
        res.settled = True
        tok_key, spend_key = self._keys(res.team_id, res.day)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.incrby(tok_key, actual_tokens - res.tokens)
            pipe.incrby(spend_key, to_micro_usd(actual_usd) - res.micro_usd)
            await pipe.execute()

    async def release(self, res: Reservation) -> None:
        """Give the whole reservation back (the request used nothing)."""
        await self.settle(res, 0, 0.0)

    async def status(self, team: TeamInfo) -> QuotaStatus:
        """Today's usage for a team."""
        tok_key, spend_key = self._keys(team.id, self._now().strftime("%Y%m%d"))
        tokens, spend = await self.redis.mget(tok_key, spend_key)
        return QuotaStatus(
            tokens_used=int(tokens or 0),
            tokens_limit=team.tokens_per_day,
            spend_used_usd=int(spend or 0) / 1_000_000,
            spend_limit_usd=team.spend_per_day_usd,
        )
