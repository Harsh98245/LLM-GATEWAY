"""Logic shared by the sync and async clients: retries, token state, request bodies, SSE."""

from __future__ import annotations

import json
import random
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .errors import GatewayError
from .models import StreamEvent

RETRY_STATUSES = frozenset({429, 502, 503, 504})
REFRESH_MARGIN_S = 60.0
DEFAULT_TIMEOUT_S = 60.0


@dataclass
class RetryConfig:
    """Exponential backoff with full jitter. ``max_retries`` excludes the first try."""

    max_retries: int = 3
    base_delay_s: float = 0.25
    max_delay_s: float = 8.0
    max_retry_after_s: float = 30.0
    rng: random.Random = field(default_factory=random.Random)

    def delay(self, attempt: int, retry_after: float | None) -> float | None:
        """Seconds to wait before retry ``attempt`` (1-based), or None to give up."""
        if retry_after is not None:
            if retry_after > self.max_retry_after_s:
                return None  # e.g. a daily quota reset: retrying now is pointless
            return retry_after
        cap = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        return self.rng.uniform(0, cap)


def is_retryable(err: GatewayError) -> bool:
    """Retry rate limits, upstream outages and in-progress idempotent requests."""
    if err.status == 0:
        return True
    if err.status == 409 and err.slug == "idempotency-in-progress":
        return True
    if err.status == 429 and err.slug in ("token-quota-exceeded", "spend-cap-reached"):
        return False  # resets at UTC midnight
    return err.status in RETRY_STATUSES


@dataclass
class TokenState:
    """A cached JWT and when it expires."""

    token: str | None = None
    expires_at: float = 0.0

    def valid(self) -> bool:
        """True if the token exists and is not about to expire."""
        return self.token is not None and time.time() < self.expires_at - REFRESH_MARGIN_S

    def update(self, body: dict[str, Any]) -> None:
        """Store a /v1/auth/token response."""
        self.token = str(body["access_token"])
        self.expires_at = time.time() + float(body.get("expires_in", 900))

    def clear(self) -> None:
        """Forget the token (after a 401)."""
        self.token = None
        self.expires_at = 0.0


def key_prefix(api_key: str) -> str:
    """The public key id (``lgw_xxxxxxxx``) used as client_id."""
    return api_key[:12]


def chat_body(
    messages: Iterable[dict[str, str]] | None,
    prompt: str | None,
    variables: dict[str, Any] | None,
    model: str | None,
    stream: bool,
    extra: dict[str, Any],
) -> dict[str, Any]:
    """Build the JSON body for POST /v1/chat, leaving out unset fields."""
    body: dict[str, Any] = {"stream": stream}
    if messages is not None:
        body["messages"] = list(messages)
    if prompt is not None:
        body["prompt"] = prompt
    if variables:
        body["variables"] = variables
    if model is not None:
        body["model"] = model
    body.update({k: v for k, v in extra.items() if v is not None})
    return body


def new_idempotency_key() -> str:
    """Random key used so that automatic retries never double-charge."""
    return f"sdk-{uuid.uuid4().hex}"


class SSEParser:
    """Incremental parser for ``event:``/``data:`` server-sent events."""

    def __init__(self) -> None:
        self._event: str | None = None
        self._data: list[str] = []

    def feed_line(self, line: str) -> StreamEvent | None:
        """Feed one line (without newline). Returns an event when a block ends."""
        if line == "":
            if self._event is None:
                return None
            data = json.loads("\n".join(self._data) or "{}")
            event = StreamEvent.model_validate({"event": self._event, "data": data})
            self._event, self._data = None, []
            return event
        if line.startswith("event:"):
            self._event = line[6:].strip()
        elif line.startswith("data:"):
            self._data.append(line[5:].strip())
        return None
