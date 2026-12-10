"""Admin routes for the prompt registry (scope: admin)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from gateway.api.deps import get_state, require_scope
from gateway.api.errors import ProblemError
from gateway.core.authn import Principal
from gateway.db.models import PromptVersion
from gateway.prompts.registry import PromptError, PromptSpec
from gateway.prompts.render import PromptRenderError, render_messages
from gateway.prompts.rollout import RolloutError
from gateway.state import AppState

router = APIRouter(prefix="/v1/admin/prompts", tags=["admin-prompts"])
admin_only = require_scope("admin")


class PromptVersionOut(BaseModel):
    """A stored prompt version."""

    name: str
    version: str
    status: str
    messages: list[dict[str, Any]]
    variables_schema: dict[str, Any]
    response_schema: dict[str, Any] | None
    default_model: str | None
    author: str
    change_note: str
    content_hash: str
    created_at: datetime
    activated_at: datetime | None
    deprecated_at: datetime | None


class RolloutIn(BaseModel):
    """Percentage weights per version; must add up to 100."""

    weights: dict[str, int] = Field(examples=[{"1.0.0": 90, "1.1.0": 10}])


class RenderIn(BaseModel):
    """Variables for a dry-run render."""

    variables: dict[str, Any] = Field(default_factory=dict)


class RenderOut(BaseModel):
    """Rendered messages (nothing is sent to a model)."""

    messages: list[dict[str, str]]


def _out(row: PromptVersion) -> PromptVersionOut:
    return PromptVersionOut(
        name=row.name,
        version=row.version,
        status=row.status,
        messages=row.messages,
        variables_schema=row.variables_schema,
        response_schema=row.response_schema,
        default_model=row.default_model,
        author=row.author,
        change_note=row.change_note,
        content_hash=row.content_hash,
        created_at=row.created_at,
        activated_at=row.activated_at,
        deprecated_at=row.deprecated_at,
    )


def _problem(exc: PromptError | RolloutError | PromptRenderError) -> ProblemError:
    if isinstance(exc, PromptError):
        return ProblemError(exc.code, exc.slug, "Prompt registry error", str(exc))
    return ProblemError(422, "invalid-prompt-request", "Invalid prompt request", str(exc))


@router.get("", response_model=list[PromptVersionOut])
async def list_prompts(
    name: str | None = None,
    _: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> list[PromptVersionOut]:
    """Every prompt version, or the versions of one prompt."""
    return [_out(r) for r in await state.prompts.list_versions(name)]


@router.post("", response_model=PromptVersionOut, status_code=201)
async def create_prompt_version(
    spec: PromptSpec,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> PromptVersionOut:
    """Create a new draft version."""
    try:
        return _out(await state.prompts.create_draft(spec, principal.key_prefix))
    except PromptError as exc:
        raise _problem(exc) from exc


@router.get("/{name}/rollout", response_model=RolloutIn)
async def get_rollout(
    name: str, _: Principal = Depends(admin_only), state: AppState = Depends(get_state)
) -> RolloutIn:
    """Current rollout weights (empty when the highest active version is used)."""
    return RolloutIn(weights=await state.prompts.get_rollout(name) or {})


@router.put("/{name}/rollout", response_model=RolloutIn)
async def set_rollout(
    name: str,
    body: RolloutIn,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> RolloutIn:
    """Set canary / A-B weights. Rolling back = setting the old version to 100."""
    try:
        return RolloutIn(
            weights=await state.prompts.set_rollout(name, body.weights, principal.key_prefix)
        )
    except (PromptError, RolloutError) as exc:
        raise _problem(exc) from exc


@router.get("/{name}/{version}", response_model=PromptVersionOut)
async def get_prompt_version(
    name: str,
    version: str,
    _: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> PromptVersionOut:
    """One version."""
    try:
        return _out(await state.prompts.get(name, version))
    except PromptError as exc:
        raise _problem(exc) from exc


@router.put("/{name}/{version}", response_model=PromptVersionOut)
async def update_prompt_draft(
    name: str,
    version: str,
    spec: PromptSpec,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> PromptVersionOut:
    """Edit a draft. Active versions are immutable (409)."""
    if (spec.name, spec.version) != (name, version):
        raise ProblemError(422, "invalid-prompt-request", "Body name/version must match the URL")
    try:
        return _out(await state.prompts.update_draft(spec, principal.key_prefix))
    except PromptError as exc:
        raise _problem(exc) from exc


@router.post("/{name}/{version}/activate", response_model=PromptVersionOut)
async def activate_prompt(
    name: str,
    version: str,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> PromptVersionOut:
    """Promote a draft to active (it becomes immutable)."""
    try:
        return _out(await state.prompts.set_status(name, version, "active", principal.key_prefix))
    except PromptError as exc:
        raise _problem(exc) from exc


@router.post("/{name}/{version}/deprecate", response_model=PromptVersionOut)
async def deprecate_prompt(
    name: str,
    version: str,
    principal: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> PromptVersionOut:
    """Deprecate an active version (it must have no rollout weight)."""
    try:
        return _out(
            await state.prompts.set_status(name, version, "deprecated", principal.key_prefix)
        )
    except PromptError as exc:
        raise _problem(exc) from exc


@router.post("/{name}/{version}/render", response_model=RenderOut)
async def render_prompt(
    name: str,
    version: str,
    body: RenderIn,
    _: Principal = Depends(admin_only),
    state: AppState = Depends(get_state),
) -> RenderOut:
    """Dry-run: render a version with variables, without calling a model."""
    try:
        row = await state.prompts.get(name, version)
        return RenderOut(
            messages=render_messages(row.messages, row.variables_schema, body.variables)
        )
    except (PromptError, PromptRenderError) as exc:
        raise _problem(exc) from exc
