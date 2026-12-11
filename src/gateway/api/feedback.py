"""POST /v1/feedback and the admin review queue for trace candidates."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from gateway.api.deps import get_state, require_scope
from gateway.api.errors import ProblemError
from gateway.core.audit import record_audit
from gateway.core.authn import Principal
from gateway.core.traces import candidate_from_payload
from gateway.db.models import Feedback, RequestLog, TraceCandidate
from gateway.state import AppState

router = APIRouter(prefix="/v1", tags=["feedback"])
admin_router = APIRouter(prefix="/v1/admin/candidates", tags=["admin"])
chat_scope = require_scope("chat")
admin_scope = require_scope("admin")


class FeedbackIn(BaseModel):
    """A rating for one response, by the request id the gateway returned."""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=8, max_length=64)
    rating: Literal["up", "down"]
    comment: str = Field(default="", max_length=1000)


class FeedbackOut(BaseModel):
    """Stored feedback."""

    id: str
    request_id: str
    rating: str
    stored_as_candidate: bool


class CandidateOut(BaseModel):
    """A redacted trace waiting for (or after) review."""

    id: str
    request_id: str
    team_id: str
    reason: str
    prompt_name: str | None
    prompt_version: str | None
    model_alias: str
    variables: dict[str, Any] | None
    messages: list[dict[str, Any]]
    output: str
    feedback: str | None
    status: str
    expected: dict[str, Any] | None
    reviewed_by: str | None


class ReviewIn(BaseModel):
    """Approve (with the correct expected answer) or reject a candidate."""

    model_config = ConfigDict(extra="forbid")
    status: Literal["approved", "rejected"]
    expected: dict[str, Any] | None = None


def _out(c: TraceCandidate) -> CandidateOut:
    return CandidateOut(
        id=c.id, request_id=c.request_id, team_id=c.team_id, reason=c.reason,
        prompt_name=c.prompt_name, prompt_version=c.prompt_version, model_alias=c.model_alias,
        variables=c.variables, messages=c.messages, output=c.output, feedback=c.feedback,
        status=c.status, expected=c.expected, reviewed_by=c.reviewed_by,
    )  # fmt: skip


@router.post("/feedback", response_model=FeedbackOut, status_code=201)
async def submit_feedback(
    body: FeedbackIn,
    principal: Principal = Depends(chat_scope),
    state: AppState = Depends(get_state),
) -> FeedbackOut:
    """Rate a response. A thumbs-down turns the redacted trace into a review candidate."""
    payload = await state.traces.get(body.request_id)
    async with state.db.session() as session:
        if payload is not None:
            owner = payload["team_id"]
        else:
            log = await session.get(RequestLog, body.request_id)
            owner = log.team_id if log else None
        if owner != principal.team.id:  # unknown, expired or another team's request
            raise ProblemError(404, "request-not-found", "No such request for your team")
        feedback = Feedback(
            request_id=body.request_id,
            team_id=principal.team.id,
            rating=body.rating,
            comment=body.comment,
        )
        session.add(feedback)
        stored = False
        if body.rating == "down" and payload is not None:
            existing = await session.execute(
                select(TraceCandidate).where(TraceCandidate.request_id == body.request_id)
            )
            candidate = existing.scalar_one_or_none()
            if candidate is None:
                session.add(candidate_from_payload(payload, "negative_feedback", "down"))
            else:
                candidate.feedback, candidate.reason = "down", "negative_feedback"
            stored = True
        try:
            await session.commit()
        except IntegrityError:  # a sampled candidate was inserted concurrently: keep the rating
            await session.rollback()
            feedback = Feedback(
                request_id=body.request_id,
                team_id=principal.team.id,
                rating=body.rating,
                comment=body.comment,
            )
            session.add(feedback)
            await session.commit()
        return FeedbackOut(
            id=feedback.id,
            request_id=body.request_id,
            rating=body.rating,
            stored_as_candidate=stored,
        )


@admin_router.get("", response_model=list[CandidateOut])
async def list_candidates(
    status: Literal["new", "approved", "rejected"] | None = Query(default="new"),
    limit: int = Query(default=100, ge=1, le=1000),
    _: Principal = Depends(admin_scope),
    state: AppState = Depends(get_state),
) -> list[CandidateOut]:
    """Candidates for review (newest first)."""
    async with state.db.session() as session:
        q = select(TraceCandidate).order_by(TraceCandidate.created_at.desc()).limit(limit)
        if status:
            q = q.where(TraceCandidate.status == status)
        return [_out(c) for c in (await session.execute(q)).scalars()]


@admin_router.post("/{candidate_id}/review", response_model=CandidateOut)
async def review_candidate(
    candidate_id: str,
    body: ReviewIn,
    principal: Principal = Depends(admin_scope),
    state: AppState = Depends(get_state),
) -> CandidateOut:
    """Approve or reject a candidate. Approval needs the expected (correct) answer."""
    if body.status == "approved" and not body.expected:
        raise ProblemError(422, "validation-error", "Approval needs 'expected'")
    async with state.db.session() as session:
        c = await session.get(TraceCandidate, candidate_id)
        if c is None:
            raise ProblemError(404, "candidate-not-found", "No such candidate")
        c.status, c.expected = body.status, body.expected
        c.reviewed_by, c.reviewed_at = principal.team.name, datetime.now(UTC)
        record_audit(session, principal.team.name, f"candidate.{body.status}", candidate_id, {})
        await session.commit()
        return _out(c)


@admin_router.get("/export", response_class=Response)
async def export_candidates(
    prompt_name: str | None = None,
    _: Principal = Depends(admin_scope),
    state: AppState = Depends(get_state),
) -> Response:
    """Approved candidates as JSONL in dataset format (input = prompt variables)."""
    async with state.db.session() as session:
        q = select(TraceCandidate).where(TraceCandidate.status == "approved")
        if prompt_name:
            q = q.where(TraceCandidate.prompt_name == prompt_name)
        rows = (await session.execute(q.order_by(TraceCandidate.created_at))).scalars().all()
    lines = [
        json.dumps(
            {
                "id": f"cand-{c.id}",
                "input": c.variables or {"messages": c.messages},
                "expected": c.expected or {},
                "meta": {
                    "source": "production",
                    "request_id": c.request_id,
                    "reason": c.reason,
                    "prompt": f"{c.prompt_name}@{c.prompt_version}" if c.prompt_name else None,
                    "reviewed_by": c.reviewed_by,
                },
            },
            ensure_ascii=False,
        )
        for c in rows
    ]
    return Response("\n".join(lines) + ("\n" if lines else ""), media_type="application/x-ndjson")
