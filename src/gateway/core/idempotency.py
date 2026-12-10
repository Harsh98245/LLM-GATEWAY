"""Idempotency-Key support for POST /v1/chat (non-streaming).

A client that retries with the same ``Idempotency-Key`` gets the first successful
response back instead of a second model call (and a second charge).

* first request:          the key is claimed (``SET NX``) as "in progress"
* same key, in progress:  409 idempotency-in-progress
* same key, other body:   422 idempotency-key-reused
* same key, finished:     the stored response is replayed with ``Idempotent-Replayed: true``
* request failed:         the claim is dropped so the client can retry

Keys are scoped per team and kept for ``idempotency_ttl_seconds`` (default 24 h).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from gateway.api.errors import ProblemError

KEY_RE = re.compile(r"^[A-Za-z0-9_\-:.]{8,128}$")
IN_PROGRESS_TTL_SECONDS = 120


@dataclass
class StoredResponse:
    """A finished response kept for replay."""

    status: int
    body: dict[str, Any]
    headers: dict[str, str]


def body_fingerprint(body: Any) -> str:
    """sha256 of the canonical JSON request body."""
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode()).hexdigest()


class IdempotencyStore:
    """Claims, completes and replays idempotent requests in Redis."""

    def __init__(self, redis: Any, ttl_seconds: int) -> None:
        self.redis = redis
        self.ttl = ttl_seconds

    @staticmethod
    def validate_key(key: str) -> None:
        """Reject keys that are too short/long or contain unexpected characters."""
        if not KEY_RE.match(key):
            raise ProblemError(
                400,
                "idempotency-key-invalid",
                "Invalid Idempotency-Key",
                "Use 8-128 characters from A-Z a-z 0-9 _ - : . (a UUID works).",
            )

    def _key(self, team_id: str, key: str) -> str:
        return f"idem:{team_id}:{key}"

    async def begin(self, team_id: str, key: str, fingerprint: str) -> StoredResponse | None:
        """Claim the key. Returns a stored response to replay, or None to go ahead."""
        self.validate_key(key)
        rkey = self._key(team_id, key)
        try:
            claimed = await self.redis.set(
                rkey,
                json.dumps({"state": "pending", "hash": fingerprint}),
                nx=True,
                ex=IN_PROGRESS_TTL_SECONDS,
            )
            if claimed:
                return None
            raw = await self.redis.get(rkey)
        except Exception as exc:
            raise ProblemError(
                503,
                "idempotency-unavailable",
                "Idempotency store unavailable",
                headers={"Retry-After": "5"},
            ) from exc
        if raw is None:  # expired between SET and GET: try once more
            return await self.begin(team_id, key, fingerprint)
        entry = json.loads(raw)
        if entry["hash"] != fingerprint:
            raise ProblemError(
                422,
                "idempotency-key-reused",
                "Idempotency-Key was already used with a different request body",
            )
        if entry["state"] == "pending":
            raise ProblemError(
                409,
                "idempotency-in-progress",
                "A request with this Idempotency-Key is still in progress",
                headers={"Retry-After": "1"},
            )
        return StoredResponse(entry["status"], entry["body"], entry["headers"])

    async def complete(
        self, team_id: str, key: str, fingerprint: str, response: StoredResponse
    ) -> None:
        """Store the finished response for replay."""
        entry = {
            "state": "done",
            "hash": fingerprint,
            "status": response.status,
            "body": response.body,
            "headers": response.headers,
        }
        await self.redis.set(self._key(team_id, key), json.dumps(entry), ex=self.ttl)

    async def abandon(self, team_id: str, key: str) -> None:
        """Drop the claim after a failure so the client may retry."""
        try:
            await self.redis.delete(self._key(team_id, key))
        except Exception:  # the claim expires on its own
            return
