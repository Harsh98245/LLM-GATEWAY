"""GET /v1/models: the model aliases the caller's team may use."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from gateway.api.deps import get_principal, get_state
from gateway.core.authn import Principal
from gateway.state import AppState

router = APIRouter(prefix="/v1", tags=["models"])


class TargetInfo(BaseModel):
    """One provider/model in an alias's fallback chain, with its price."""

    provider: str
    model: str
    input_usd_per_mtok: float
    output_usd_per_mtok: float


class ModelInfo(BaseModel):
    """A model alias as seen by API callers."""

    id: str
    kind: Literal["chat", "embedding"]
    description: str
    live: bool
    available: bool
    deprecated: bool
    sunset: str | None
    targets: list[TargetInfo]


class ModelList(BaseModel):
    """Response of GET /v1/models."""

    object: Literal["list"] = "list"
    data: list[ModelInfo]
    pricing_verified: bool
    pricing_note: str


@router.get("/models", response_model=ModelList)
async def list_models(
    principal: Principal = Depends(get_principal), state: AppState = Depends(get_state)
) -> ModelList:
    """List aliases this team may call, including fallback targets and (unverified) prices."""
    models_cfg = state.config.models
    data: list[ModelInfo] = []
    for alias, cfg in sorted(models_cfg.aliases.items()):
        if not principal.team.can_use_alias(alias):
            continue
        live = models_cfg.is_live_alias(alias)
        available = not live or (state.settings.enable_live_providers and principal.team.allow_live)
        targets = [
            TargetInfo(
                provider=t.provider,
                model=t.model,
                input_usd_per_mtok=models_cfg.price_for(t.provider, t.model).input_per_mtok,
                output_usd_per_mtok=models_cfg.price_for(t.provider, t.model).output_per_mtok,
            )
            for t in cfg.targets
        ]
        data.append(
            ModelInfo(
                id=alias,
                kind=cfg.kind,
                description=cfg.description,
                live=live,
                available=available,
                deprecated=cfg.deprecated,
                sunset=cfg.sunset,
                targets=targets,
            )
        )
    return ModelList(
        data=data,
        pricing_verified=models_cfg.pricing_verified,
        pricing_note=models_cfg.pricing_note,
    )
