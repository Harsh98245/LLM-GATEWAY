"""Short-lived, redacted request/response payloads for the feedback loop.

After a successful chat, the gateway keeps the *redacted* messages it sent to the provider
and the reply it returned (after output guardrails) in Redis for
``trace_payload_ttl_seconds`` (default 24 h). Nothing unredacted is stored, and payloads
never go to the request log or to metrics.

Two things turn a payload into a ``TraceCandidate`` row for human review:

* a random sample of requests (``GATEWAY_TRACE_SAMPLE_RATE``), and
* every response that gets a thumbs-down through ``POST /v1/feedback``.

Reviewers approve or reject candidates through the admin API; approved ones are exported
and promoted into golden datasets with ``llm-eval promote``.
"""

from __future__ import annotations

import json
import logging
import random
from typing import Any

from gateway.db.models import TraceCandidate
from gateway.guardrails.pii import redact_text

logger = logging.getLogger("gateway.traces")


def redact_value(value: Any) -> Any:
    """Redact personal data in every string inside a JSON-like value."""
    if isinstance(value, str):
        return redact_text(value)[0]
    if isinstance(value, dict):
        return {k: redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    return value


class TraceStore:
    """Keeps redacted payloads in Redis and samples candidates."""

    def __init__(
        self, redis: Any, ttl_seconds: int, sample_rate: float, rng: random.Random | None = None
    ) -> None:
        self.redis = redis
        self.ttl = ttl_seconds
        self.sample_rate = sample_rate
        self.rng = rng or random.Random()

    @staticmethod
    def key(request_id: str) -> str:
        """Redis key for a payload."""
        return f"trace:{request_id}"

    async def capture(self, payload: dict[str, Any]) -> TraceCandidate | None:
        """Store a payload; return a candidate row if this request was sampled."""
        # Redact again here: under "flag"/"allow" policies the messages were not redacted.
        payload = {
            **payload,
            "variables": redact_value(payload.get("variables")),
            "messages": redact_value(payload.get("messages", [])),
            "output": redact_value(payload.get("output", "")),
        }
        try:
            await self.redis.set(self.key(payload["request_id"]), json.dumps(payload), ex=self.ttl)
        except Exception:  # the feedback loop is best effort; never fail the request
            logger.warning("trace payload not stored")
        if self.sample_rate > 0 and self.rng.random() < self.sample_rate:
            return candidate_from_payload(payload, reason="sampled")
        return None

    async def get(self, request_id: str) -> dict[str, Any] | None:
        """Fetch a stored payload (None if expired or never stored)."""
        raw = await self.redis.get(self.key(request_id))
        if raw is None:
            return None
        data: dict[str, Any] = json.loads(raw)
        return data


def candidate_from_payload(
    payload: dict[str, Any], reason: str, feedback: str | None = None
) -> TraceCandidate:
    """Build a TraceCandidate row from a stored payload."""
    return TraceCandidate(
        request_id=payload["request_id"],
        team_id=payload["team_id"],
        reason=reason,
        prompt_name=payload.get("prompt_name"),
        prompt_version=payload.get("prompt_version"),
        model_alias=payload.get("model_alias", ""),
        variables=payload.get("variables"),
        messages=payload.get("messages", []),
        output=payload.get("output", ""),
        feedback=feedback,
        status="new",
    )
