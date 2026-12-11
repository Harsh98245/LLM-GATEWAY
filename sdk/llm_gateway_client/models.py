"""Response models. Unknown fields are kept (``extra="allow"``) so newer gateways that add
fields do not break older clients."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow")


class Usage(_Model):
    """Token counts."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class Cost(_Model):
    """Estimated cost in USD."""

    estimated_usd: float = 0.0
    pricing_verified: bool = False


class CacheInfo(_Model):
    """Response cache outcome."""

    status: str = "bypass"


class PromptRef(_Model):
    """Prompt name and the exact version that was used."""

    name: str
    version: str


class GuardrailDecision(_Model):
    """One guardrail decision (no matched content is ever returned)."""

    stage: str
    check: str
    action: str
    detail: dict[str, Any] = Field(default_factory=dict)


class Message(_Model):
    """Assistant output message."""

    role: str = "assistant"
    content: str = ""


class ChatResponse(_Model):
    """Response of POST /v1/chat."""

    id: str
    request_id: str
    model: str
    provider: str
    provider_model: str
    prompt: PromptRef | None = None
    output: Message
    finish_reason: str = "stop"
    usage: Usage
    cost: Cost
    cache: CacheInfo = Field(default_factory=CacheInfo)
    guardrails: list[GuardrailDecision] = Field(default_factory=list)
    fallback_used: bool = False
    attempts: int = 1
    latency_ms: float = 0.0
    warnings: list[str] = Field(default_factory=list)

    @property
    def text(self) -> str:
        """Shortcut for ``output.content``."""
        return self.output.content


class EmbeddingItem(_Model):
    """One embedding vector."""

    index: int
    embedding: list[float]


class EmbeddingsResponse(_Model):
    """Response of POST /v1/embeddings."""

    request_id: str
    data: list[EmbeddingItem]
    model: str
    provider: str
    provider_model: str
    usage: Usage
    cost: Cost


class StreamEvent(_Model):
    """A server-sent event from a streaming chat: ``meta``, ``delta``, ``done`` or ``error``."""

    event: Literal["meta", "delta", "done", "error"]
    data: dict[str, Any]

    @property
    def text(self) -> str:
        """Text of a ``delta`` event (empty for other events)."""
        return str(self.data.get("text", "")) if self.event == "delta" else ""


class FeedbackResponse(_Model):
    """Response of POST /v1/feedback."""

    id: str
    request_id: str
    rating: str
    stored_as_candidate: bool = False
