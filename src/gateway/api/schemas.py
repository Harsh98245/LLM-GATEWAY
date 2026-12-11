"""Request and response models for the public /v1 API."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChatMessageIn(BaseModel):
    """One message sent by the caller."""

    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str = Field(max_length=100_000)


class ResponseFormat(BaseModel):
    """Ask for JSON output that must match a JSON Schema (checked by output guardrails)."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["json_schema"] = "json_schema"
    json_schema: dict[str, Any]

    @field_validator("json_schema")
    @classmethod
    def _valid_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        import jsonschema

        try:
            jsonschema.Draft202012Validator.check_schema(value)
        except jsonschema.SchemaError as exc:
            raise ValueError(f"not a valid JSON Schema: {exc.message[:200]}") from exc
        if len(json.dumps(value)) > 20_000:
            raise ValueError("json_schema is too large (max 20 000 characters)")
        return value


class ChatRequest(BaseModel):
    """POST /v1/chat. Send ``messages``, a ``prompt`` reference with ``variables``, or both."""

    model_config = ConfigDict(extra="forbid")
    model: str | None = Field(
        default=None, max_length=64, description="Model alias; defaults to the prompt's alias"
    )
    messages: list[ChatMessageIn] = Field(default_factory=list, max_length=64)
    prompt: str | None = Field(
        default=None,
        max_length=140,
        pattern=r"^[a-z0-9][a-z0-9_-]*(@\d+\.\d+\.\d+)?$",
        description="Prompt name, or name@version (e.g. support-triage@1.1.0)",
    )
    variables: dict[str, Any] = Field(default_factory=dict)
    max_tokens: int = Field(default=512, ge=1, le=8192)
    temperature: float | None = Field(
        default=None,
        ge=0,
        le=2,
        description="Passed to OpenAI-compatible providers; Anthropic ignores sampling params",
    )
    stop: list[str] | None = Field(default=None, max_length=4)
    stream: bool = False
    cache: bool = Field(default=False, description="Opt in to the exact-match response cache")
    response_format: ResponseFormat | None = None
    user: str | None = Field(
        default=None, max_length=128, description="Opaque end-user id for sticky rollouts"
    )
    metadata: dict[str, str] = Field(default_factory=dict, max_length=16)

    @field_validator("variables")
    @classmethod
    def _limit_variables(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > 32:
            raise ValueError("at most 32 variables")
        return value


class Usage(BaseModel):
    """Token counts for one request."""

    input_tokens: int
    output_tokens: int
    total_tokens: int


class Cost(BaseModel):
    """Estimated cost. ``pricing_verified`` is false until the price table is checked by hand."""

    estimated_usd: float
    pricing_verified: bool


CacheStatus = Literal["hit", "miss", "bypass"]


class CacheInfo(BaseModel):
    """Response-cache outcome: hit, miss (stored) or bypass (not requested / not cacheable)."""

    status: CacheStatus


class PromptRef(BaseModel):
    """Which prompt version produced the request."""

    name: str
    version: str


class GuardrailDecisionOut(BaseModel):
    """One guardrail decision that changed or flagged the request."""

    stage: Literal["input", "output"]
    check: str
    action: str
    detail: dict[str, Any] = Field(default_factory=dict)


class ChatMessageOut(BaseModel):
    """The assistant's reply."""

    role: Literal["assistant"] = "assistant"
    content: str


class ChatResponse(BaseModel):
    """Response of POST /v1/chat."""

    id: str
    request_id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    provider: str
    provider_model: str
    prompt: PromptRef | None = None
    output: ChatMessageOut
    finish_reason: str
    usage: Usage
    cost: Cost
    cache: CacheInfo
    guardrails: list[GuardrailDecisionOut] = Field(default_factory=list)
    fallback_used: bool = False
    attempts: int = 1
    latency_ms: float
    warnings: list[str] = Field(default_factory=list)


class EmbeddingsRequest(BaseModel):
    """POST /v1/embeddings."""

    model_config = ConfigDict(extra="forbid")
    model: str = Field(default="embed-default", max_length=64)
    input: str | list[str] = Field(description="Text or list of texts (max 128)")

    @field_validator("input")
    @classmethod
    def _limit_input(cls, value: str | list[str]) -> str | list[str]:
        items = [value] if isinstance(value, str) else value
        if not items or len(items) > 128:
            raise ValueError("input must have 1-128 items")
        if any(len(t) > 20_000 for t in items):
            raise ValueError("each input must be at most 20000 characters")
        return value


class EmbeddingItem(BaseModel):
    """One embedding vector."""

    index: int
    embedding: list[float]


class EmbeddingsResponse(BaseModel):
    """Response of POST /v1/embeddings."""

    object: Literal["list"] = "list"
    request_id: str
    data: list[EmbeddingItem]
    model: str
    provider: str
    provider_model: str
    usage: Usage
    cost: Cost
    fallback_used: bool = False


class CompletionRequest(BaseModel):
    """Deprecated POST /v1/completions body (plain text prompt)."""

    model_config = ConfigDict(extra="forbid")
    model: str = Field(default="chat-default", max_length=64)
    prompt: str = Field(max_length=100_000)
    max_tokens: int = Field(default=256, ge=1, le=4096)


class CompletionResponse(BaseModel):
    """Deprecated response shape kept for old clients."""

    id: str
    object: Literal["text_completion"] = "text_completion"
    model: str
    text: str
    usage: Usage
