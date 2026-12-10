"""POST /v1/embeddings."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response

from gateway.api.deps import get_state, require_scope
from gateway.api.schemas import EmbeddingsRequest, EmbeddingsResponse
from gateway.core.authn import Principal
from gateway.service import ChatService
from gateway.state import AppState

router = APIRouter(prefix="/v1", tags=["embeddings"])


@router.post("/embeddings", response_model=EmbeddingsResponse)
async def create_embeddings(
    body: EmbeddingsRequest,
    response: Response,
    principal: Principal = Depends(require_scope("embed")),
    state: AppState = Depends(get_state),
) -> EmbeddingsResponse:
    """Embed one text or a batch of texts with an embedding alias."""
    result, headers = await ChatService(state).embed(principal, body)
    response.headers.update(headers)
    return result
