"""Provider interface shared by every adapter (fake, Anthropic, OpenAI-compatible)."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

ErrorKind = Literal[
    "timeout", "rate_limit", "server_error", "connection", "unavailable", "auth", "invalid_request"
]


@dataclass
class ProviderRequest:
    """A provider-neutral chat request. ``messages`` may include system messages."""

    model: str
    messages: list[dict[str, str]]
    max_tokens: int = 512
    temperature: float | None = None
    stop: list[str] | None = None
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderResponse:
    """A complete chat reply with token usage."""

    text: str
    input_tokens: int
    output_tokens: int
    finish_reason: str
    model: str


@dataclass
class StreamDelta:
    """A piece of streamed text."""

    text: str


@dataclass
class StreamEnd:
    """The final stream event, carrying usage."""

    input_tokens: int
    output_tokens: int
    finish_reason: str


StreamEvent = StreamDelta | StreamEnd


@dataclass
class EmbeddingResponse:
    """Embedding vectors for a batch of inputs."""

    vectors: list[list[float]]
    input_tokens: int
    model: str


class ProviderError(Exception):
    """A provider call failed. ``retryable`` says whether trying again could help."""

    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        retryable: bool,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.status = status
        self.retry_after = retry_after

    @property
    def allows_fallback(self) -> bool:
        """True if another provider might succeed (everything except a bad request)."""
        return self.kind != "invalid_request"


class Provider(ABC):
    """Base class for provider adapters."""

    def __init__(self, name: str, *, live: bool, timeout_s: float) -> None:
        self.name = name
        self.live = live
        self.timeout_s = timeout_s

    @abstractmethod
    async def chat(self, req: ProviderRequest) -> ProviderResponse:
        """Return a complete reply."""

    @abstractmethod
    def stream(self, req: ProviderRequest) -> AsyncIterator[StreamEvent]:
        """Yield StreamDelta events and finish with exactly one StreamEnd."""

    @abstractmethod
    async def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse:
        """Return one vector per input."""

    async def aclose(self) -> None:
        """Release network resources (no-op by default)."""
        return None


def estimate_tokens(text: str) -> int:
    """Rough token estimate (about four characters per token), never below 1."""
    return max(1, math.ceil(len(text) / 4))


def split_system(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    """Separate system messages (joined) from the conversation messages."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    rest = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
    return system, rest
