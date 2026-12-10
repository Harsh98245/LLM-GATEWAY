"""The request pipeline behind /v1/chat and /v1/embeddings.

Order of steps for a chat request (each step has its own span):
auth (FastAPI dependency) -> alias check -> build messages -> provider call through the
router -> usage and cost -> response.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from gateway.api.errors import ProblemError
from gateway.api.schemas import (
    CacheInfo,
    CacheStatus,
    ChatMessageOut,
    ChatRequest,
    ChatResponse,
    Cost,
    EmbeddingItem,
    EmbeddingsRequest,
    EmbeddingsResponse,
    GuardrailDecisionOut,
    PromptRef,
    Usage,
)
from gateway.config import AliasConfig
from gateway.core.authn import Principal
from gateway.core.pricing import estimate_cost, worst_case_cost
from gateway.core.quota import Reservation
from gateway.core.router import AliasNotFoundError, NoTargetsAvailableError, RouteInfo
from gateway.db.models import RequestLog
from gateway.obs import metrics
from gateway.obs.context import request_id_var
from gateway.obs.tracing import span
from gateway.prompts.registry import PromptError
from gateway.prompts.render import PromptRenderError, render_messages
from gateway.providers.base import (
    ProviderError,
    ProviderRequest,
    StreamDelta,
    StreamEnd,
    StreamEvent,
    estimate_tokens,
)
from gateway.state import AppState


@dataclass
class PreparedChat:
    """Everything decided before the provider is called."""

    request_id: str
    principal: Principal
    alias: str
    alias_cfg: AliasConfig
    provider_req: ProviderRequest
    prompt: PromptRef | None = None
    warnings: list[str] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    decisions: list[GuardrailDecisionOut] = field(default_factory=list)
    reservation: Reservation | None = None
    variables: dict[str, Any] | None = None
    response_schema: dict[str, Any] | None = None
    started: float = field(default_factory=time.perf_counter)


def deprecation_headers(cfg: AliasConfig) -> dict[str, str]:
    """Deprecation/Sunset headers for a deprecated alias (empty dict otherwise)."""
    if not cfg.deprecated:
        return {}
    headers = {"Deprecation": "true"}
    if cfg.sunset:
        headers["Sunset"] = cfg.sunset
    return headers


def map_routing_error(exc: Exception) -> ProblemError:
    """Translate router/provider failures into problem+json errors."""
    if isinstance(exc, AliasNotFoundError):
        return ProblemError(404, "model-not-found", "Unknown model alias", str(exc))
    if isinstance(exc, NoTargetsAvailableError):
        metrics.ERRORS.labels(type="upstream_unavailable").inc()
        if exc.all_open:
            return ProblemError(
                503,
                "upstream-unavailable",
                "All providers for this model are unavailable",
                "Circuit breakers are open; retry later.",
                {"Retry-After": "10"},
            )
        return ProblemError(
            502, "upstream-error", "All providers for this model failed", "; ".join(exc.errors)
        )
    if isinstance(exc, ProviderError):
        metrics.ERRORS.labels(type=f"provider_{exc.kind}").inc()
        if exc.kind == "invalid_request":
            return ProblemError(
                400, "upstream-rejected-request", "The provider rejected the request", str(exc)
            )
        return ProblemError(502, "upstream-error", "Provider error", exc.kind)
    raise exc


class ChatService:
    """Runs chat and embedding requests through every gateway step."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    # ----- shared checks -------------------------------------------------------------
    def _check_alias(self, principal: Principal, alias: str, kind: str) -> AliasConfig:
        cfg = self.state.config.models.aliases.get(alias)
        if cfg is None or cfg.kind != kind:
            raise ProblemError(404, "model-not-found", "Unknown model alias", alias)
        if not principal.team.can_use_alias(alias):
            raise ProblemError(403, "model-not-allowed", "Your team may not use this model", alias)
        if self.state.config.models.is_live_alias(alias) and not (
            self.state.settings.enable_live_providers and principal.team.allow_live
        ):
            raise ProblemError(
                403,
                "live-provider-disabled",
                "Live providers are not enabled for this team",
                "Needs GATEWAY_ENABLE_LIVE_PROVIDERS=true and allow_live on the team.",
            )
        return cfg

    async def _enforce_limits(self, p: PreparedChat, input_tokens: int, max_out: int) -> None:
        """Rate limit, then reserve daily tokens and spend (hard stop). Fails closed."""
        team = p.principal.team
        try:
            with span("limits.check", team=team.name):
                decision = await self.state.limiter.check(team.id, team.rpm)
                p.headers["X-RateLimit-Limit"] = str(decision.limit)
                p.headers["X-RateLimit-Remaining"] = str(decision.remaining)
                if not decision.allowed:
                    metrics.RATE_LIMITED.labels(team=team.name, reason="rpm").inc()
                    raise ProblemError(
                        429,
                        "rate-limited",
                        "Too many requests",
                        f"Team limit is {decision.limit} requests per minute.",
                        {"Retry-After": str(decision.retry_after_s), **p.headers},
                    )
                price = max(
                    (
                        self.state.config.models.price_for(t.provider, t.model)
                        for t in p.alias_cfg.targets
                    ),
                    key=lambda pr: pr.input_per_mtok + pr.output_per_mtok,
                )
                tokens = input_tokens + max_out
                p.reservation = await self.state.quotas.reserve(
                    team, tokens, worst_case_cost(price, input_tokens, max_out)
                )
        except ProblemError:
            raise
        except Exception as exc:  # Redis down: limits cannot be checked, so refuse.
            metrics.ERRORS.labels(type="limits_unavailable").inc()
            raise ProblemError(
                503,
                "limits-unavailable",
                "Rate limits cannot be checked right now",
                headers={"Retry-After": "5"},
            ) from exc

    async def _settle(self, p: PreparedChat, tokens: int, cost: float) -> None:
        if p.reservation is not None:
            try:
                await self.state.quotas.settle(p.reservation, tokens, cost)
            except Exception:  # best effort; reserved amount stays counted (safe side)
                metrics.ERRORS.labels(type="quota_settle_failed").inc()

    # ----- chat ----------------------------------------------------------------------
    async def prepare(self, principal: Principal, req: ChatRequest) -> PreparedChat:
        """Validate the request and build the provider request (no provider call yet)."""
        request_id = request_id_var.get()
        messages: list[dict[str, str]] = []
        prompt_ref: PromptRef | None = None
        warnings: list[str] = []
        response_schema = req.response_format.json_schema if req.response_format else None
        default_alias = "chat-default"
        if req.prompt:
            with span("prompt.render", prompt=req.prompt):
                try:
                    row, prompt_warnings = await self.state.prompts.resolve(
                        req.prompt,
                        sticky_key=req.user or request_id,
                        allow_draft=principal.has_scope("eval"),
                    )
                    messages = render_messages(row.messages, row.variables_schema, req.variables)
                except PromptError as exc:
                    raise ProblemError(exc.code, exc.slug, "Prompt error", str(exc)) from exc
                except PromptRenderError as exc:
                    raise ProblemError(
                        422, "prompt-variables-invalid", "Prompt could not be rendered", str(exc)
                    ) from exc
            prompt_ref = PromptRef(name=row.name, version=row.version)
            warnings.extend(prompt_warnings)
            default_alias = row.default_model or default_alias
            response_schema = response_schema or row.response_schema
        elif req.variables:
            raise ProblemError(422, "validation-error", "variables need a prompt reference")
        messages += [m.model_dump() for m in req.messages]
        if not messages:
            raise ProblemError(422, "validation-error", "Send messages or a prompt reference")
        if len(messages) > self.state.settings.max_messages:
            raise ProblemError(422, "validation-error", "Too many messages")
        alias = req.model or default_alias
        cfg = self._check_alias(principal, alias, "chat")
        provider_req = ProviderRequest(
            model="",
            messages=messages,
            max_tokens=req.max_tokens,
            temperature=req.temperature,
            stop=req.stop,
        )
        prepared = PreparedChat(
            request_id=request_id,
            principal=principal,
            alias=alias,
            alias_cfg=cfg,
            provider_req=provider_req,
            prompt=prompt_ref,
            variables=dict(req.variables) if req.prompt else None,
            response_schema=response_schema,
            warnings=warnings,
            headers=deprecation_headers(cfg),
        )
        if cfg.deprecated:
            prepared.warnings.append(f"model alias {alias} is deprecated (sunset {cfg.sunset})")
        # Conservative input estimate (1 token per 2 chars) so the reservation is an upper bound.
        est_input = sum(len(m["content"]) for m in messages) // 2 + 8 * len(messages)
        await self._enforce_limits(prepared, est_input, req.max_tokens)
        return prepared

    def _cost(self, provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
        price = self.state.config.models.price_for(provider, model)
        return estimate_cost(price, tokens_in, tokens_out)

    def _record(
        self,
        p: PreparedChat,
        *,
        endpoint: str,
        info: RouteInfo | None,
        tokens_in: int,
        tokens_out: int,
        cost: float,
        status: str,
        error_type: str | None = None,
        cache_status: CacheStatus = "bypass",
    ) -> None:
        team = p.principal.team.name
        latency = time.perf_counter() - p.started
        metrics.REQUESTS.labels(route=endpoint, status=status, team=team).inc()
        metrics.REQUEST_LATENCY.labels(route=endpoint, model_alias=p.alias, team=team).observe(
            latency
        )
        metrics.TOKENS.labels(team=team, model_alias=p.alias, direction="in").inc(tokens_in)
        metrics.TOKENS.labels(team=team, model_alias=p.alias, direction="out").inc(tokens_out)
        metrics.COST.labels(team=team, model_alias=p.alias).inc(cost)
        self.state.usage.add(
            RequestLog(
                id=p.request_id,
                team_id=p.principal.team.id,
                key_prefix=p.principal.key_prefix,
                endpoint=endpoint,
                model_alias=p.alias,
                provider=info.provider if info else "",
                model=info.model if info else "",
                prompt_name=p.prompt.name if p.prompt else None,
                prompt_version=p.prompt.version if p.prompt else None,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                cost_usd=cost,
                latency_ms=latency * 1000,
                status=status,
                error_type=error_type,
                cache_status=cache_status,
                fallback_used=bool(info and info.fallback_used),
            )
        )

    def _response(
        self,
        p: PreparedChat,
        info: RouteInfo,
        text: str,
        finish: str,
        tokens_in: int,
        tokens_out: int,
        cost: float,
        cache_status: CacheStatus,
    ) -> ChatResponse:
        return ChatResponse(
            id=p.request_id,
            request_id=p.request_id,
            created=int(time.time()),
            model=p.alias,
            provider=info.provider,
            provider_model=info.model,
            prompt=p.prompt,
            output=ChatMessageOut(content=text),
            finish_reason=finish,
            usage=Usage(
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                total_tokens=tokens_in + tokens_out,
            ),
            cost=Cost(
                estimated_usd=cost, pricing_verified=self.state.config.models.pricing_verified
            ),
            cache=CacheInfo(status=cache_status),
            guardrails=p.decisions,
            fallback_used=info.fallback_used,
            attempts=info.attempts,
            latency_ms=round((time.perf_counter() - p.started) * 1000, 2),
            warnings=p.warnings,
        )

    async def complete(
        self, principal: Principal, req: ChatRequest
    ) -> tuple[ChatResponse, dict[str, str]]:
        """Run a non-streaming chat request end to end."""
        p = await self.prepare(principal, req)
        try:
            with span("router.chat", alias=p.alias):
                result, info = await self.state.router.chat(p.alias, p.provider_req)
        except (AliasNotFoundError, NoTargetsAvailableError, ProviderError) as exc:
            await self._settle(p, 0, 0.0)
            problem = map_routing_error(exc)
            self._record(
                p,
                endpoint="chat",
                info=None,
                tokens_in=0,
                tokens_out=0,
                cost=0.0,
                status="error",
                error_type=problem.slug,
            )
            raise problem from exc
        cost = self._cost(info.provider, info.model, result.input_tokens, result.output_tokens)
        await self._settle(p, result.input_tokens + result.output_tokens, cost)
        self._record(
            p,
            endpoint="chat",
            info=info,
            tokens_in=result.input_tokens,
            tokens_out=result.output_tokens,
            cost=cost,
            status="ok",
        )
        response = self._response(
            p,
            info,
            result.text,
            result.finish_reason,
            result.input_tokens,
            result.output_tokens,
            cost,
            "bypass",
        )
        return response, {
            **p.headers,
            "X-Model-Used": f"{info.provider}/{info.model}",
            "X-Cache": "bypass",
        }

    async def stream(
        self, principal: Principal, req: ChatRequest
    ) -> tuple[AsyncIterator[str], dict[str, str]]:
        """Open a streaming chat. Errors before the first token become normal problem responses."""
        p = await self.prepare(principal, req)
        try:
            events, info = await self.state.router.stream(p.alias, p.provider_req)
        except (AliasNotFoundError, NoTargetsAvailableError, ProviderError) as exc:
            await self._settle(p, 0, 0.0)
            problem = map_routing_error(exc)
            self._record(
                p,
                endpoint="chat_stream",
                info=None,
                tokens_in=0,
                tokens_out=0,
                cost=0.0,
                status="error",
                error_type=problem.slug,
            )
            raise problem from exc
        headers = {
            **p.headers,
            "X-Model-Used": f"{info.provider}/{info.model}",
            "X-Cache": "bypass",
        }
        return self._sse(p, info, events), headers

    async def _sse(
        self, p: PreparedChat, info: RouteInfo, events: AsyncIterator[StreamEvent]
    ) -> AsyncIterator[str]:
        meta = {
            "id": p.request_id,
            "model": p.alias,
            "provider": info.provider,
            "provider_model": info.model,
        }
        parts: list[str] = []
        end: StreamEnd | None = None
        settled = False
        try:
            yield _sse_event("meta", meta)
            try:
                async for event in events:
                    if isinstance(event, StreamDelta):
                        parts.append(event.text)
                        yield _sse_event("delta", {"text": event.text})
                    else:
                        end = event
            except ProviderError as exc:
                partial = estimate_tokens("".join(parts)) if parts else 0
                await self._settle(p, partial, self._cost(info.provider, info.model, 0, partial))
                settled = True
                problem = map_routing_error(exc)
                self._record(
                    p,
                    endpoint="chat_stream",
                    info=info,
                    tokens_in=0,
                    tokens_out=partial,
                    cost=0.0,
                    status="error",
                    error_type=problem.slug,
                )
                yield _sse_event("error", problem.to_dict())
                return
            text = "".join(parts)
            tokens_in = (
                end.input_tokens
                if end and end.input_tokens
                else sum(estimate_tokens(m["content"]) for m in p.provider_req.messages)
            )
            tokens_out = end.output_tokens if end and end.output_tokens else estimate_tokens(text)
            cost = self._cost(info.provider, info.model, tokens_in, tokens_out)
            await self._settle(p, tokens_in + tokens_out, cost)
            settled = True
            self._record(
                p,
                endpoint="chat_stream",
                info=info,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost=cost,
                status="ok",
            )
            final = self._response(
                p,
                info,
                text,
                end.finish_reason if end else "stop",
                tokens_in,
                tokens_out,
                cost,
                "bypass",
            )
            yield _sse_event("done", final.model_dump())
        finally:
            if not settled:  # client went away mid-stream: count what was used so far
                used_in = sum(estimate_tokens(m["content"]) for m in p.provider_req.messages)
                used_out = estimate_tokens("".join(parts)) if parts else 0
                cost = self._cost(info.provider, info.model, used_in, used_out)
                await self._settle(p, used_in + used_out, cost)

    # ----- embeddings ----------------------------------------------------------------
    async def embed(
        self, principal: Principal, req: EmbeddingsRequest
    ) -> tuple[EmbeddingsResponse, dict[str, str]]:
        """Embed one or more texts."""
        cfg = self._check_alias(principal, req.model, "embedding")
        inputs = [req.input] if isinstance(req.input, str) else list(req.input)
        p = PreparedChat(
            request_id=request_id_var.get(),
            principal=principal,
            alias=req.model,
            alias_cfg=cfg,
            provider_req=ProviderRequest(model="", messages=[]),
            headers=deprecation_headers(cfg),
        )
        await self._enforce_limits(p, sum(len(t) for t in inputs) // 2 + len(inputs), 0)
        try:
            with span("router.embed", alias=req.model, inputs=len(inputs)):
                result, info = await self.state.router.embed(req.model, inputs)
        except (AliasNotFoundError, NoTargetsAvailableError, ProviderError) as exc:
            await self._settle(p, 0, 0.0)
            problem = map_routing_error(exc)
            self._record(
                p,
                endpoint="embeddings",
                info=None,
                tokens_in=0,
                tokens_out=0,
                cost=0.0,
                status="error",
                error_type=problem.slug,
            )
            raise problem from exc
        cost = self._cost(info.provider, info.model, result.input_tokens, 0)
        await self._settle(p, result.input_tokens, cost)
        self._record(
            p,
            endpoint="embeddings",
            info=info,
            tokens_in=result.input_tokens,
            tokens_out=0,
            cost=cost,
            status="ok",
        )
        response = EmbeddingsResponse(
            request_id=p.request_id,
            data=[EmbeddingItem(index=i, embedding=v) for i, v in enumerate(result.vectors)],
            model=req.model,
            provider=info.provider,
            provider_model=info.model,
            usage=Usage(
                input_tokens=result.input_tokens, output_tokens=0, total_tokens=result.input_tokens
            ),
            cost=Cost(
                estimated_usd=cost, pricing_verified=self.state.config.models.pricing_verified
            ),
            fallback_used=info.fallback_used,
        )
        return response, {**p.headers, "X-Model-Used": f"{info.provider}/{info.model}"}


def _sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
