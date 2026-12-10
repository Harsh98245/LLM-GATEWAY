"""POST /v1/chat (JSON or server-sent events) and the deprecated POST /v1/completions."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import format_datetime

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import JSONResponse, StreamingResponse

from gateway.api.deps import get_state, require_scope
from gateway.api.errors import ProblemError
from gateway.api.schemas import (
    ChatMessageIn,
    ChatRequest,
    ChatResponse,
    CompletionRequest,
    CompletionResponse,
)
from gateway.core.authn import Principal
from gateway.core.idempotency import StoredResponse, body_fingerprint
from gateway.service import ChatService
from gateway.state import AppState

router = APIRouter(prefix="/v1", tags=["chat"])
chat_scope = require_scope("chat")

# Deprecation policy for /v1/completions (see docs/API.md): announced 2026-12-01,
# removed after the sunset date. Headers follow RFC 9745 (Deprecation) and RFC 8594 (Sunset).
COMPLETIONS_DEPRECATED_AT = datetime(2026, 12, 1, tzinfo=UTC)
COMPLETIONS_SUNSET_AT = datetime(2027, 6, 30, 23, 59, 59, tzinfo=UTC)


def completions_deprecation_headers() -> dict[str, str]:
    """Headers attached to every /v1/completions response."""
    return {
        "Deprecation": f"@{int(COMPLETIONS_DEPRECATED_AT.timestamp())}",
        "Sunset": format_datetime(COMPLETIONS_SUNSET_AT, usegmt=True),
        "Link": (
            '</v1/chat>; rel="successor-version", '
            '</docs/API.md#deprecation-policy>; rel="deprecation"'
        ),
    }


@router.post(
    "/chat",
    response_model=ChatResponse,
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "JSON, or SSE when stream=true"}
    },
)
async def chat(
    body: ChatRequest,
    response: Response,
    principal: Principal = Depends(chat_scope),
    state: AppState = Depends(get_state),
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        description="Retry-safe key (non-streaming only). The first response is replayed.",
    ),
) -> ChatResponse | StreamingResponse | JSONResponse:
    """Chat with a model alias, using raw messages and/or a registered prompt."""
    service = ChatService(state)
    if body.stream:
        if idempotency_key:
            raise ProblemError(
                400,
                "idempotency-not-supported",
                "Idempotency-Key is not supported for streaming requests",
            )
        events, headers = await service.stream(principal, body)
        return StreamingResponse(
            events,
            media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    if not idempotency_key:
        result, headers = await service.complete(principal, body)
        response.headers.update(headers)
        return result

    store, team_id = state.idempotency, principal.team.id
    fingerprint = body_fingerprint(body.model_dump(mode="json"))
    replay = await store.begin(team_id, idempotency_key, fingerprint)
    if replay is not None:
        return JSONResponse(
            replay.body,
            status_code=replay.status,
            headers={**replay.headers, "Idempotent-Replayed": "true"},
        )
    try:
        result, headers = await service.complete(principal, body)
    except BaseException:
        await store.abandon(team_id, idempotency_key)
        raise
    payload = result.model_dump(mode="json")
    await store.complete(
        team_id, idempotency_key, fingerprint, StoredResponse(200, payload, headers)
    )
    return JSONResponse(payload, headers=headers)


@router.post("/completions", response_model=CompletionResponse, deprecated=True)
async def legacy_completions(
    body: CompletionRequest,
    response: Response,
    principal: Principal = Depends(chat_scope),
    state: AppState = Depends(get_state),
) -> CompletionResponse:
    """Deprecated text-completion shape. Use POST /v1/chat instead."""
    chat_body = ChatRequest(
        model=body.model,
        messages=[ChatMessageIn(role="user", content=body.prompt)],
        max_tokens=body.max_tokens,
    )
    result, headers = await ChatService(state).complete(principal, chat_body)
    response.headers.update({**headers, **completions_deprecation_headers()})
    return CompletionResponse(
        id=result.id, model=result.model, text=result.output.content, usage=result.usage
    )
