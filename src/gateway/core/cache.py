"""Exact-match response cache in Redis, scoped per team.

The key covers everything that changes the answer: team, alias, prompt name@version,
the messages actually sent to the provider (after input redaction), generation params,
the response schema and the guardrail policy. Only successful replies that passed output
checks are stored. Opt-in per request (``"cache": true``). Redis errors turn the cache
off for that request instead of failing it (the cache is an optimisation only).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from typing import Any

from gateway.obs import metrics

logger = logging.getLogger("gateway.cache")


@dataclass
class CachedReply:
    """What is stored for a cache entry (output already passed the output guardrails)."""

    text: str
    finish_reason: str
    input_tokens: int
    output_tokens: int
    provider: str
    model: str


def cache_key(team_id: str, parts: dict[str, Any]) -> str:
    """Stable Redis key: ``cache:{team}:{sha256 of the canonical JSON of parts}``."""
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"cache:{team_id}:{hashlib.sha256(canonical.encode()).hexdigest()}"


class ResponseCache:
    """Get/put cached chat replies with a TTL."""

    def __init__(self, redis: Any, ttl_seconds: int) -> None:
        self.redis = redis
        self.ttl = ttl_seconds

    async def get(self, key: str) -> CachedReply | None:
        """Return the cached reply, or None on miss or Redis error."""
        try:
            raw = await self.redis.get(key)
        except Exception:
            logger.warning("cache read failed; continuing without cache")
            metrics.CACHE.labels(result="error").inc()
            return None
        if raw is None:
            metrics.CACHE.labels(result="miss").inc()
            return None
        metrics.CACHE.labels(result="hit").inc()
        return CachedReply(**json.loads(raw))

    async def put(self, key: str, reply: CachedReply) -> None:
        """Store a reply (errors are logged and ignored)."""
        try:
            await self.redis.set(key, json.dumps(asdict(reply)), ex=self.ttl)
        except Exception:
            logger.warning("cache write failed")
            metrics.CACHE.labels(result="error").inc()
