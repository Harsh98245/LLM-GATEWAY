# Architecture, explained

This document has two parts. Part 1 explains how the system fits together and why it is
built that way. Part 2 is a reference entry for every public function, class and method,
generated from the code and checked in CI (`make docs-check`), so it cannot drift.

## Part 1: how it works

### The big picture

```mermaid
flowchart LR
  subgraph Clients
    SDK[Python SDK] --- APP[Example apps]
    EK[evalkit CLI]
  end
  SDK -->|HTTPS + API key or JWT| GW
  EK -->|in-process or HTTP| GW
  subgraph GW[Gateway: FastAPI, one worker per container]
    MW[Middleware: request id, tracing, access log, body limit] --> AUTH[Auth + scopes]
    AUTH --> SVC[ChatService pipeline]
    SVC --> RT[Router: retries, breakers, fallback]
  end
  RT --> FAKE[Fake providers]
  RT -.->|only when enabled| LIVE[Anthropic / OpenAI-compatible]
  SVC <--> REDIS[(Redis: limits, quotas, cache, idempotency, traces)]
  SVC --> PG[(Postgres: teams, keys, prompts, logs, audit, candidates)]
  GW --> OTEL[OTel collector] --> JAEGER[Jaeger]
  PROM[Prometheus] -->|/metrics| GW
  PROM --> GRAF[Grafana]
```

Three packages live in this repository:

| Package | Path | Role |
|---|---|---|
| `gateway` | `src/gateway` | The service. |
| `evalkit` | `src/evalkit` | Offline and live evaluation, comparison and regression gates (`llm-eval`). |
| `llm_gateway_client` | `sdk/llm_gateway_client` | The typed Python SDK, published separately (`sdk/pyproject.toml`). |

evalkit talks to the gateway only through the SDK. Its default target is an in-process
gateway (SQLite in a temporary folder, fakeredis, freshly generated keys), so the same code
path runs in CI with no services and no cost.

### Life of a chat request

`POST /v1/chat` is handled by `ChatService` in `src/gateway/service.py`. The order matters,
and every step is a separate method so it can be tested on its own.

1. **Middleware** (`api/middleware.py`, `obs/`). Assigns or validates `X-Request-ID`, opens
   an OpenTelemetry server span, writes one access-log line, and refuses bodies over
   256 KiB before they are parsed. Security headers are added here.
2. **Authentication** (`core/authn.py`). A bearer value starting `lgw_` is an API key: it is
   hashed with SHA-256 and compared in constant time. Anything else is a JWT (HS256 only;
   issuer, audience and expiry checked), and the key it was issued from (`kid`) is checked
   again, so a revoked key also kills its tokens. Keys and teams are cached in process for
   30 seconds; admin changes invalidate the cache.
3. **Prompt rendering** (`prompts/`). If the request names a prompt, the registry resolves
   the version. An explicit `name@version` wins; otherwise the weighted rollout picks one,
   sticky per `user`. Variables are validated against the prompt's JSON Schema and rendered
   in a sandboxed Jinja environment.
4. **Alias check.** The model alias must exist, match the endpoint kind and be in the team's
   allowlist. Deprecated aliases add `Deprecation`/`Sunset` headers and a warning.
5. **Limits** (`core/ratelimit.py`, `core/quota.py`). A Redis token bucket (one Lua script,
   atomic) enforces requests per minute. The quota step then *reserves* the worst case
   (input tokens plus `max_tokens`, priced at the most expensive target of the alias)
   against the daily token quota and USD cap. If Redis is unreachable, the request is
   refused with 503: limits fail closed because the spend cap is the cost-safety guarantee.
6. **Input guardrails** (`guardrails/`). The team's policy runs PII detection (redact or
   block) and prompt-injection heuristics on user-controlled text only (system prompts are
   trusted). Every decision is recorded; matched text never is.
7. **Cache** (`core/cache.py`). Opt-in per request (`cache: true`). The key hashes the team,
   alias, rendered messages and parameters, so teams never share entries.
8. **Router** (`core/router.py`). Tries the alias's targets in order. Each target has a
   circuit breaker (5 consecutive failures open it for 10 s, then one trial call). Retryable
   errors are retried with exponential backoff and full jitter, honouring `Retry-After`.
   Errors that are the caller's fault (invalid request) do not trip breakers and do not fall
   back.
9. **Output guardrails.** JSON Schema validation (502 `output-invalid` when the model breaks
   the contract), PII-leak redaction or blocking, the system-prompt leak check (refuses a
   reply that repeats any system-prompt line of 24 or more characters), and a length cap.
10. **Settle and record** (`core/usage.py`). The quota reservation is settled to the real
    tokens and cost. A request-log row, guardrail events and, when sampled, a redacted
    trace payload are queued for a background writer that inserts in batches, so the
    database is off the request path.

**Streaming.** When none of the output checks can block the reply, tokens stream live and
pass through `StreamRedactor`, which holds back the last 64 characters so a phone number
split across chunks is still redacted. When a check *can* block (an enforced JSON schema, a
PII block policy, or a system prompt with the leak check set to block), the gateway
completes the call first and then replays it as server-sent events. Correctness wins over
time-to-first-token, and the trade-off is documented in the README's Decisions.

**Idempotency** (`core/idempotency.py`). With an `Idempotency-Key`, the first request
claims the key in Redis. A concurrent duplicate gets 409, and a retry after completion gets
the stored response. Reusing a key with a different body is a 422. The SDK sends a key on
every non-streaming chat, so its retries never double-charge.

### Data model

| Table | Holds | Written by |
|---|---|---|
| `teams` | Limits, scopes, alias allowlist, guardrail policy, `allow_live` | seed, admin API |
| `api_keys` | Prefix, SHA-256 hash, scopes, expiry, revocation, rotation link | admin API |
| `prompt_versions` | Template, variables schema, response schema, status, author, content hash | seed, admin API |
| `request_logs` | Metadata only: team, alias, provider, tokens, cost, latency, status, cache | usage writer |
| `guardrail_events` | Stage, check, action and a short detail (never the matched text) | usage writer |
| `trace_candidates` | Redacted variables or messages of sampled or thumbs-down requests, review status | usage writer, review API |
| `audit_log` | Actor key prefix, action, target, details | admin API |

Redis holds everything short-lived: rate-limit buckets, daily quota counters (expire after
two days), the response cache, idempotency records, and redacted trace payloads (24 h).

### Providers

All providers implement one interface (`providers/base.py`): `chat`, `stream` and `embed`
with a normalised request and response, plus typed `ProviderError` kinds (`rate_limit`,
`timeout`, `server_error`, `unavailable`, `invalid_request`...) that drive retries and fallback.

- **Fake** (`providers/fake.py`, `providers/simulator.py`): deterministic replies with
  simulated latency, an injectable error rate and an outage switch, used by tests, CI,
  offline evals and load tests. Its "models" behave differently on purpose (fake-small is
  worse than fake-large) so evals have something real to measure.
- **Anthropic** (`providers/anthropic.py`): the official SDK and the Messages API.
- **OpenAI-compatible** (`providers/openai_compat.py`): plain httpx against any compatible
  endpoint.

A live provider is built only when three switches agree: `GATEWAY_ENABLE_LIVE_PROVIDERS`,
the provider's `live: true`, and the calling team's `allow_live`. Base URLs must match an
exact allowlist (`core/ssrf.py`).

### Observability

- **Logs** (`obs/logging.py`): one JSON object per line with request id, team and trace id.
  A scrubber removes API keys, bearer tokens, provider keys and personal data from every
  string, including exception text.
- **Metrics** (`obs/metrics.py`): requests, latency, provider latency and errors, tokens,
  cost, cache results, guardrail decisions, breaker state and fallbacks. Labels are bounded
  (team, alias, provider), never user input.
- **Traces** (`obs/tracing.py`): a server span per request and child spans for limits, prompt
  rendering, guardrails, routing and each provider call, exported over OTLP.
- **Dashboards and alerts**: `infra/grafana` (generated by `scripts/build_dashboard.py`) and
  `infra/prometheus/alerts.yml`, where each alert links to a [RUNBOOK](RUNBOOK.md) section.

### evalkit

An **eval definition** (`evals/definitions/*.yaml`) names a dataset, a task, the target
prompt or model, an optional judge, and gate rules. `run_eval` sends every example through
the gateway with bounded concurrency, scores it with the task's metrics, and writes a run
folder: `manifest.json` (git commit, dataset hash, prompt versions, models, settings),
`summary.json` (each metric with a bootstrap 95% CI), `results.jsonl` (per example) and
`report.md`.

- `compare` pairs two runs by example id and reports each metric's difference with a paired
  bootstrap CI and p-value, plus the examples that flipped.
- `gate` checks absolute floors and ceilings and regression limits against a stored
  baseline; CI runs it on every pull request.
- Judges (`judges/llm_judge.py`) are calibrated against reference labels before their scores
  are used (`judge-calibration`, `judge-pairwise`). Pairwise judging runs both orders to
  measure position bias.
- The feedback loop closes through `trace_candidates`: reviewed candidates are exported and
  `promote` appends them to a golden dataset after de-duplication and a PII check.

### Configuration

| Where | What |
|---|---|
| Environment (`GATEWAY_*`, `.env`) | Secrets, URLs, feature switches (`config.Settings`) |
| `configs/models.yaml` | Providers, aliases with ordered fallbacks, price table, SSRF allowlist |
| `configs/teams.yaml` | Seeded teams with limits, scopes and policies |
| `configs/guardrails.yaml` | Guardrail policies (`strict`, `default`, `permissive`, `off`) |
| `prompts/<name>/<version>.yaml`, `prompts/rollouts.yaml` | Versioned prompts and rollout weights |

Configuration is validated with Pydantic at start-up; an invalid file stops the service
instead of failing later on a request.

## Part 2: reference

Every public function, class and method, grouped by module. Each name links to its source line.

<!-- BEGIN:reference -->
<!-- Generated by scripts/check_docs_coverage.py --write. Do not edit by hand. -->

481 public functions, classes and methods.

### `gateway.api.admin`

Admin routes (scope: admin): teams, API keys, providers and the audit log.

| Name | Kind | What it does |
|---|---|---|
| [`TeamIn`](../src/gateway/api/admin.py#L29) | class | Fields for creating a team. |
| [`TeamPatch`](../src/gateway/api/admin.py#L43) | class | Fields that may be changed on a team. Omitted fields stay as they are. |
| [`TeamOut`](../src/gateway/api/admin.py#L56) | class | A team as returned by the admin API. |
| [`KeyIn`](../src/gateway/api/admin.py#L72) | class | Fields for creating an API key. |
| [`KeyOut`](../src/gateway/api/admin.py#L80) | class | Key metadata. The secret is never returned except once at creation. |
| [`KeyCreated`](../src/gateway/api/admin.py#L94) | class | Returned once when a key is created or rotated. Store ``api_key`` now; it is not kept. |
| [`RotateIn`](../src/gateway/api/admin.py#L100) | class | Rotation options. |
| [`AuditOut`](../src/gateway/api/admin.py#L106) | class | One audit log row. |
| [`list_teams(_, state)`](../src/gateway/api/admin.py#L156) | async function | List every team. |
| [`create_team(body, principal, state)`](../src/gateway/api/admin.py#L166) | async function | Create a team. |
| [`update_team(team_id, body, principal, state)`](../src/gateway/api/admin.py#L183) | async function | Change a team's limits, aliases, policy or active flag. |
| [`list_keys(team_id, _, state)`](../src/gateway/api/admin.py#L205) | async function | List a team's keys (prefixes only, never secrets). |
| [`create_key(team_id, body, principal, state)`](../src/gateway/api/admin.py#L244) | async function | Create an API key. The full key is returned once and only its hash is stored. |
| [`rotate_key(key_id, body, principal, state)`](../src/gateway/api/admin.py#L266) | async function | Issue a replacement key; the old key keeps working for ``grace_hours`` then expires. |
| [`revoke_key(key_id, principal, state)`](../src/gateway/api/admin.py#L295) | async function | Revoke a key immediately in this process (other workers within 30 seconds). |
| [`list_audit(limit, _, state)`](../src/gateway/api/admin.py#L312) | async function | Most recent audit entries first. |
| [`ProviderStatus`](../src/gateway/api/admin.py#L337) | class | Health view of one provider. |
| [`FaultsIn`](../src/gateway/api/admin.py#L348) | class | Simulated faults for a fake provider (dev and load tests only). |
| [`list_providers(_, state)`](../src/gateway/api/admin.py#L371) | async function | Configured providers with circuit-breaker state (and simulated faults for fakes). |
| [`set_provider_faults(name, body, principal, state)`](../src/gateway/api/admin.py#L379) | async function | Turn simulated faults on or off. Only for fake providers, only if fault injection is on. |

### `gateway.api.admin_prompts`

Admin routes for the prompt registry (scope: admin).

| Name | Kind | What it does |
|---|---|---|
| [`PromptVersionOut`](../src/gateway/api/admin_prompts.py#L24) | class | A stored prompt version. |
| [`RolloutIn`](../src/gateway/api/admin_prompts.py#L42) | class | Percentage weights per version; must add up to 100. |
| [`RenderIn`](../src/gateway/api/admin_prompts.py#L48) | class | Variables for a dry-run render. |
| [`RenderOut`](../src/gateway/api/admin_prompts.py#L54) | class | Rendered messages (nothing is sent to a model). |
| [`list_prompts(name, _, state)`](../src/gateway/api/admin_prompts.py#L85) | async function | Every prompt version, or the versions of one prompt. |
| [`create_prompt_version(spec, principal, state)`](../src/gateway/api/admin_prompts.py#L95) | async function | Create a new draft version. |
| [`get_rollout(name, _, state)`](../src/gateway/api/admin_prompts.py#L108) | async function | Current rollout weights (empty when the highest active version is used). |
| [`set_rollout(name, body, principal, state)`](../src/gateway/api/admin_prompts.py#L116) | async function | Set canary / A-B weights. Rolling back = setting the old version to 100. |
| [`get_prompt_version(name, version, _, state)`](../src/gateway/api/admin_prompts.py#L132) | async function | One version. |
| [`update_prompt_draft(name, version, spec, principal, state)`](../src/gateway/api/admin_prompts.py#L146) | async function | Edit a draft. Active versions are immutable (409). |
| [`activate_prompt(name, version, principal, state)`](../src/gateway/api/admin_prompts.py#L163) | async function | Promote a draft to active (it becomes immutable). |
| [`deprecate_prompt(name, version, principal, state)`](../src/gateway/api/admin_prompts.py#L177) | async function | Deprecate an active version (it must have no rollout weight). |
| [`render_prompt(name, version, body, _, state)`](../src/gateway/api/admin_prompts.py#L193) | async function | Dry-run: render a version with variables, without calling a model. |

### `gateway.api.auth`

POST /v1/auth/token: exchange an API key for a short-lived, scoped JWT.

| Name | Kind | What it does |
|---|---|---|
| [`TokenRequest`](../src/gateway/api/auth.py#L21) | class | OAuth2 client-credentials fields, sent as JSON. |
| [`TokenResponse`](../src/gateway/api/auth.py#L34) | class | An access token for the Authorization header. |
| [`issue_token(body, state)`](../src/gateway/api/auth.py#L44) | async function | Verify the API key and issue a JWT limited to the requested scopes. |

### `gateway.api.chat`

POST /v1/chat (JSON or server-sent events) and the deprecated POST /v1/completions.

| Name | Kind | What it does |
|---|---|---|
| [`completions_deprecation_headers()`](../src/gateway/api/chat.py#L34) | function | Headers attached to every /v1/completions response. |
| [`chat(body, response, principal, state, idempotency_key)`](../src/gateway/api/chat.py#L53) | async function | Chat with a model alias, using raw messages and/or a registered prompt. |
| [`legacy_completions(body, response, principal, state)`](../src/gateway/api/chat.py#L106) | async function | Deprecated text-completion shape. Use POST /v1/chat instead. |

### `gateway.api.deps`

FastAPI dependencies: app state, authentication and scope checks.

| Name | Kind | What it does |
|---|---|---|
| [`get_state(request)`](../src/gateway/api/deps.py#L18) | function | Return the AppState attached to the app at startup. |
| [`get_principal(request, creds)`](../src/gateway/api/deps.py#L24) | async function | Authenticate the caller from ``Authorization: Bearer`` or ``X-API-Key``. |
| [`require_scope(scope)`](../src/gateway/api/deps.py#L44) | function | Dependency factory: the caller must hold ``scope`` (least privilege). |

### `gateway.api.embeddings`

POST /v1/embeddings.

| Name | Kind | What it does |
|---|---|---|
| [`create_embeddings(body, response, principal, state)`](../src/gateway/api/embeddings.py#L17) | async function | Embed one text or a batch of texts with an embedding alias. |

### `gateway.api.errors`

RFC 9457 problem+json errors and the exception handlers that produce them.

| Name | Kind | What it does |
|---|---|---|
| [`Problem`](../src/gateway/api/errors.py#L21) | class | The problem+json body every error response uses (extra members allowed). |
| [`ProblemError`](../src/gateway/api/errors.py#L52) | class | An error that is returned to the client as application/problem+json. |
| [`ProblemError.to_dict(instance)`](../src/gateway/api/errors.py#L76) | method | Return the problem document as a dict. |
| [`problem_response(exc, instance)`](../src/gateway/api/errors.py#L92) | function | Render a ProblemError as a JSON response with the problem media type. |
| [`install_error_handlers(app)`](../src/gateway/api/errors.py#L118) | function | Register handlers so every error leaves the API as problem+json. |

### `gateway.api.feedback`

POST /v1/feedback and the admin review queue for trace candidates.

| Name | Kind | What it does |
|---|---|---|
| [`FeedbackIn`](../src/gateway/api/feedback.py#L28) | class | A rating for one response, by the request id the gateway returned. |
| [`FeedbackOut`](../src/gateway/api/feedback.py#L37) | class | Stored feedback. |
| [`CandidateOut`](../src/gateway/api/feedback.py#L46) | class | A redacted trace waiting for (or after) review. |
| [`ReviewIn`](../src/gateway/api/feedback.py#L65) | class | Approve (with the correct expected answer) or reject a candidate. |
| [`submit_feedback(body, principal, state)`](../src/gateway/api/feedback.py#L83) | async function | Rate a response. A thumbs-down turns the redacted trace into a review candidate. |
| [`list_candidates(status, limit, _, state)`](../src/gateway/api/feedback.py#L137) | async function | Candidates for review (newest first). |
| [`review_candidate(candidate_id, body, principal, state)`](../src/gateway/api/feedback.py#L152) | async function | Approve or reject a candidate. Approval needs the expected (correct) answer. |
| [`export_candidates(prompt_name, _, state)`](../src/gateway/api/feedback.py#L173) | async function | Approved candidates as JSONL in dataset format (input = prompt variables). |

### `gateway.api.middleware`

Pure-ASGI middleware: request ids and request-size limits.

| Name | Kind | What it does |
|---|---|---|
| [`new_request_id()`](../src/gateway/api/middleware.py#L18) | function | Return a fresh request id such as ``req_3f2a...``. |
| [`RequestIdMiddleware`](../src/gateway/api/middleware.py#L23) | class | Assigns every request an id (or keeps a valid client X-Request-ID) and echoes it back. |
| [`BodySizeLimitMiddleware`](../src/gateway/api/middleware.py#L57) | class | Rejects bodies over ``max_bytes`` with 413 problem+json, even without Content-Length. |

### `gateway.api.models`

GET /v1/models: the model aliases the caller's team may use.

| Name | Kind | What it does |
|---|---|---|
| [`TargetInfo`](../src/gateway/api/models.py#L17) | class | One provider/model in an alias's fallback chain, with its price. |
| [`ModelInfo`](../src/gateway/api/models.py#L26) | class | A model alias as seen by API callers. |
| [`ModelList`](../src/gateway/api/models.py#L39) | class | Response of GET /v1/models. |
| [`list_models(principal, state)`](../src/gateway/api/models.py#L49) | async function | List aliases this team may call, including fallback targets and (unverified) prices. |

### `gateway.api.schemas`

Request and response models for the public /v1 API.

| Name | Kind | What it does |
|---|---|---|
| [`ChatMessageIn`](../src/gateway/api/schemas.py#L11) | class | One message sent by the caller. |
| [`ResponseFormat`](../src/gateway/api/schemas.py#L19) | class | Ask for JSON output that must match a JSON Schema (checked by output guardrails). |
| [`ChatRequest`](../src/gateway/api/schemas.py#L40) | class | POST /v1/chat. Send ``messages``, a ``prompt`` reference with ``variables``, or both. |
| [`Usage`](../src/gateway/api/schemas.py#L79) | class | Token counts for one request. |
| [`Cost`](../src/gateway/api/schemas.py#L87) | class | Estimated cost. ``pricing_verified`` is false until the price table is checked by hand. |
| [`CacheInfo`](../src/gateway/api/schemas.py#L97) | class | Response-cache outcome: hit, miss (stored) or bypass (not requested / not cacheable). |
| [`PromptRef`](../src/gateway/api/schemas.py#L103) | class | Which prompt version produced the request. |
| [`GuardrailDecisionOut`](../src/gateway/api/schemas.py#L110) | class | One guardrail decision that changed or flagged the request. |
| [`ChatMessageOut`](../src/gateway/api/schemas.py#L119) | class | The assistant's reply. |
| [`ChatResponse`](../src/gateway/api/schemas.py#L126) | class | Response of POST /v1/chat. |
| [`EmbeddingsRequest`](../src/gateway/api/schemas.py#L149) | class | POST /v1/embeddings. |
| [`EmbeddingItem`](../src/gateway/api/schemas.py#L167) | class | One embedding vector. |
| [`EmbeddingsResponse`](../src/gateway/api/schemas.py#L174) | class | Response of POST /v1/embeddings. |
| [`CompletionRequest`](../src/gateway/api/schemas.py#L188) | class | Deprecated POST /v1/completions body (plain text prompt). |
| [`CompletionResponse`](../src/gateway/api/schemas.py#L197) | class | Deprecated response shape kept for old clients. |

### `gateway.api.usage`

GET /v1/usage: per-day usage and cost for the caller's team.

| Name | Kind | What it does |
|---|---|---|
| [`UsageRow`](../src/gateway/api/usage.py#L20) | class | Aggregated usage for one day and model alias. |
| [`QuotaToday`](../src/gateway/api/usage.py#L33) | class | Today's (UTC) usage against the team's daily limits, from Redis. |
| [`UsageReport`](../src/gateway/api/usage.py#L42) | class | Response of GET /v1/usage. |
| [`get_usage(days, team, principal, state)`](../src/gateway/api/usage.py#L55) | async function | Usage for the last ``days`` days (UTC). Logs are written in batches, so allow ~1 s lag. |

### `gateway.config`

Runtime settings (environment variables) and YAML configuration (configs/).

| Name | Kind | What it does |
|---|---|---|
| [`Settings`](../src/gateway/config.py#L18) | class | Process settings read from GATEWAY_* environment variables or .env. |
| [`ProviderConfig`](../src/gateway/config.py#L64) | class | One provider endpoint (fake, anthropic or openai_compat). |
| [`Target`](../src/gateway/config.py#L78) | class | A concrete provider + model that an alias can route to. |
| [`AliasConfig`](../src/gateway/config.py#L85) | class | A public model alias with an ordered fallback chain. |
| [`Price`](../src/gateway/config.py#L96) | class | USD per one million tokens. |
| [`ModelsConfig`](../src/gateway/config.py#L103) | class | Contents of configs/models.yaml. |
| [`ModelsConfig.price_for(provider, model)`](../src/gateway/config.py#L130) | method | Return the price entry for a provider/model pair. |
| [`ModelsConfig.is_live_alias(alias)`](../src/gateway/config.py#L134) | method | True if any target of the alias uses a live (billed) provider. |
| [`TeamConfig`](../src/gateway/config.py#L140) | class | A team definition from configs/teams.yaml. |
| [`TeamsConfig`](../src/gateway/config.py#L154) | class | Contents of configs/teams.yaml. |
| [`PiiInputConfig`](../src/gateway/config.py#L160) | class | Personal-data detection on input. |
| [`InjectionConfig`](../src/gateway/config.py#L171) | class | Prompt-injection detection on input. |
| [`InputPolicy`](../src/gateway/config.py#L181) | class | All input checks for one policy. |
| [`OutputPolicy`](../src/gateway/config.py#L188) | class | All output checks for one policy. |
| [`GuardrailPolicy`](../src/gateway/config.py#L200) | class | A named guardrail policy. |
| [`GuardrailsConfig`](../src/gateway/config.py#L208) | class | Contents of configs/guardrails.yaml. |
| [`GuardrailsConfig.policy(name)`](../src/gateway/config.py#L214) | method | Return the named policy, falling back to the default policy. |
| [`AppConfig`](../src/gateway/config.py#L219) | class | All YAML configuration in one object. |
| [`load_app_config(config_dir)`](../src/gateway/config.py#L245) | function | Load and validate models.yaml, teams.yaml and guardrails.yaml from a directory. |
| [`get_settings()`](../src/gateway/config.py#L255) | function | Return the process-wide Settings (cached). |

### `gateway.core.audit`

Append-only audit trail for administrative actions.

| Name | Kind | What it does |
|---|---|---|
| [`record_audit(session, actor, action, target, detail)`](../src/gateway/core/audit.py#L12) | function | Add an audit row to the session (committed with the caller's transaction). |

### `gateway.core.authn`

Authentication: turns an API key or JWT into a Principal, with short in-process caches.

| Name | Kind | What it does |
|---|---|---|
| [`TeamInfo`](../src/gateway/core/authn.py#L22) | class | A read-only snapshot of a team's settings. |
| [`TeamInfo.can_use_alias(alias)`](../src/gateway/core/authn.py#L36) | method | True if the team may call this model alias. |
| [`Principal`](../src/gateway/core/authn.py#L42) | class | The authenticated caller of one request. |
| [`Principal.has_scope(scope)`](../src/gateway/core/authn.py#L51) | method | True if the caller holds the scope. |
| [`team_info_from_row(team)`](../src/gateway/core/authn.py#L72) | function | Convert a Team row into an immutable TeamInfo. |
| [`Authenticator`](../src/gateway/core/authn.py#L88) | class | Validates API keys and JWTs. Revocations take effect within CACHE_SECONDS. |
| [`Authenticator.invalidate()`](../src/gateway/core/authn.py#L97) | method | Drop all cached keys and teams (called after admin changes). |
| [`Authenticator.get_team(team_id)`](../src/gateway/core/authn.py#L102) | async method | Return a team snapshot, cached for CACHE_SECONDS. |
| [`Authenticator.authenticate_api_key(key)`](../src/gateway/core/authn.py#L147) | async method | Verify a raw API key and return the Principal. |
| [`Authenticator.authenticate_jwt(token)`](../src/gateway/core/authn.py#L160) | async method | Verify an access token and return the Principal. The issuing key must still be valid. |
| [`Authenticator.authenticate(credential)`](../src/gateway/core/authn.py#L180) | async method | Accept either an API key (lgw_...) or a JWT. |
| [`Authenticator.fingerprint(key)`](../src/gateway/core/authn.py#L187) | method | Short non-reversible fingerprint for logs (never log the key itself). |

### `gateway.core.cache`

Exact-match response cache in Redis, scoped per team.

| Name | Kind | What it does |
|---|---|---|
| [`CachedReply`](../src/gateway/core/cache.py#L24) | class | What is stored for a cache entry (output already passed the output guardrails). |
| [`cache_key(team_id, parts)`](../src/gateway/core/cache.py#L35) | function | Stable Redis key: ``cache:{team}:{sha256 of the canonical JSON of parts}``. |
| [`ResponseCache`](../src/gateway/core/cache.py#L41) | class | Get/put cached chat replies with a TTL. |
| [`ResponseCache.get(key)`](../src/gateway/core/cache.py#L48) | async method | Return the cached reply, or None on miss or Redis error. |
| [`ResponseCache.put(key, reply)`](../src/gateway/core/cache.py#L62) | async method | Store a reply (errors are logged and ignored). |

### `gateway.core.circuit_breaker`

Per-provider circuit breaker (closed -> open -> half-open -> closed).

| Name | Kind | What it does |
|---|---|---|
| [`CircuitBreaker`](../src/gateway/core/circuit_breaker.py#L13) | class | Stops calls to a provider after repeated failures, then probes it again. |
| [`CircuitBreaker.state()`](../src/gateway/core/circuit_breaker.py#L48) | method | Current state, moving open -> half_open once the recovery time has passed. |
| [`CircuitBreaker.allow()`](../src/gateway/core/circuit_breaker.py#L55) | method | True if a call may go to the provider now. |
| [`CircuitBreaker.record_success()`](../src/gateway/core/circuit_breaker.py#L65) | method | A call succeeded: reset failures and close the circuit. |
| [`CircuitBreaker.record_failure()`](../src/gateway/core/circuit_breaker.py#L71) | method | A call failed: count it, and open the circuit if the threshold is reached. |
| [`BreakerBoard`](../src/gateway/core/circuit_breaker.py#L87) | class | One breaker per provider name, created on first use. |
| [`BreakerBoard.get(provider)`](../src/gateway/core/circuit_breaker.py#L101) | method | Return the breaker for a provider. |
| [`BreakerBoard.states()`](../src/gateway/core/circuit_breaker.py#L109) | method | Snapshot of every breaker's state. |

### `gateway.core.idempotency`

Idempotency-Key support for POST /v1/chat (non-streaming).

| Name | Kind | What it does |
|---|---|---|
| [`StoredResponse`](../src/gateway/core/idempotency.py#L30) | class | A finished response kept for replay. |
| [`body_fingerprint(body)`](../src/gateway/core/idempotency.py#L38) | function | sha256 of the canonical JSON request body. |
| [`IdempotencyStore`](../src/gateway/core/idempotency.py#L44) | class | Claims, completes and replays idempotent requests in Redis. |
| [`IdempotencyStore.validate_key(key)`](../src/gateway/core/idempotency.py#L52) | method | Reject keys that are too short/long or contain unexpected characters. |
| [`IdempotencyStore.begin(team_id, key, fingerprint)`](../src/gateway/core/idempotency.py#L65) | async method | Claim the key. Returns a stored response to replay, or None to go ahead. |
| [`IdempotencyStore.complete(team_id, key, fingerprint, response)`](../src/gateway/core/idempotency.py#L104) | async method | Store the finished response for replay. |
| [`IdempotencyStore.abandon(team_id, key)`](../src/gateway/core/idempotency.py#L117) | async method | Drop the claim after a failure so the client may retry. |

### `gateway.core.keys`

API key generation/hashing and JWT issue/verify.

| Name | Kind | What it does |
|---|---|---|
| [`generate_api_key()`](../src/gateway/core/keys.py#L19) | function | Create a new key. Returns (full_key, prefix), e.g. ("lgw_1a2b3c4d_...", "lgw_1a2b3c4d"). |
| [`key_prefix(key)`](../src/gateway/core/keys.py#L25) | function | Return the visible prefix of a well-formed key, or None if the format is wrong. |
| [`hash_api_key(key)`](../src/gateway/core/keys.py#L31) | function | SHA-256 hex digest of the key. Keys are 192-bit random, so a fast hash is sufficient. |
| [`verify_api_key(key, stored_hash)`](../src/gateway/core/keys.py#L36) | function | Constant-time comparison of a presented key against a stored hash. |
| [`issue_jwt(*, secret, issuer, audience, ttl_seconds, team_id, team_name, scopes, kid)`](../src/gateway/core/keys.py#L41) | function | Sign a short-lived HS256 access token. Returns (token, expires_in_seconds). |
| [`decode_jwt(token, *, secret, issuer, audience)`](../src/gateway/core/keys.py#L69) | function | Verify signature, expiry, issuer and audience. Raises jwt.PyJWTError on any failure. |

### `gateway.core.pricing`

Cost estimates from the price table in configs/models.yaml (prices need manual verification).

| Name | Kind | What it does |
|---|---|---|
| [`estimate_cost(price, input_tokens, output_tokens)`](../src/gateway/core/pricing.py#L8) | function | USD cost of one call, e.g. 1000 in + 500 out at $2/$10 per Mtok = 0.007. |
| [`worst_case_cost(price, input_tokens, max_tokens)`](../src/gateway/core/pricing.py#L15) | function | Upper bound used to reserve spend before a call (assumes all max_tokens are used). |
| [`to_micro_usd(usd)`](../src/gateway/core/pricing.py#L20) | function | Convert dollars to integer micro-dollars (used for exact counters in Redis). |

### `gateway.core.quota`

Daily token quota and spend cap per team, enforced as a hard stop with reservations.

| Name | Kind | What it does |
|---|---|---|
| [`Reservation`](../src/gateway/core/quota.py#L44) | class | Tokens and micro-dollars held for one in-flight request. |
| [`QuotaStatus`](../src/gateway/core/quota.py#L55) | class | Today's usage against the limits. |
| [`seconds_until_utc_midnight(now)`](../src/gateway/core/quota.py#L64) | function | Seconds left in the current UTC day (at least 1). |
| [`QuotaManager`](../src/gateway/core/quota.py#L70) | class | Reserve, settle and release daily token and spend budgets. |
| [`QuotaManager.reserve(team, tokens, usd)`](../src/gateway/core/quota.py#L85) | async method | Hold budget or raise 429 problem+json if a daily limit would be exceeded. |
| [`QuotaManager.settle(res, actual_tokens, actual_usd)`](../src/gateway/core/quota.py#L121) | async method | Replace the reserved amounts with what the request really used. |
| [`QuotaManager.release(res)`](../src/gateway/core/quota.py#L132) | async method | Give the whole reservation back (the request used nothing). |
| [`QuotaManager.status(team)`](../src/gateway/core/quota.py#L136) | async method | Today's usage for a team. |

### `gateway.core.ratelimit`

Per-team requests-per-minute limit: a token bucket stored in Redis and updated atomically.

| Name | Kind | What it does |
|---|---|---|
| [`RateDecision`](../src/gateway/core/ratelimit.py#L42) | class | Outcome of one rate-limit check. |
| [`RateLimiter`](../src/gateway/core/ratelimit.py#L51) | class | Token bucket per team. Clock is injectable for tests. |
| [`RateLimiter.check(team_id, rpm, cost)`](../src/gateway/core/ratelimit.py#L59) | async method | Take ``cost`` tokens from the team's bucket if available. |

### `gateway.core.redis_client`

Redis client factory. ``fakeredis://`` gives an in-process Redis for tests and offline evals.

| Name | Kind | What it does |
|---|---|---|
| [`create_redis(url)`](../src/gateway/core/redis_client.py#L10) | function | Return an async Redis client (real, or fakeredis when url starts with fakeredis://). |

### `gateway.core.retries`

Retries with exponential backoff and full jitter.

| Name | Kind | What it does |
|---|---|---|
| [`RetryPolicy`](../src/gateway/core/retries.py#L12) | class | How many attempts to make and how long to wait between them. |
| [`RetryPolicy.backoff(attempt, rng)`](../src/gateway/core/retries.py#L19) | method | Full-jitter delay before attempt ``attempt + 1`` (attempt counts from 1). |
| [`RetriesExhaustedError`](../src/gateway/core/retries.py#L25) | class | All attempts failed; ``last`` is the final exception. |
| [`call_with_retries(fn, policy, *, should_retry, retry_after, can_continue, rng, sleep)`](../src/gateway/core/retries.py#L34) | async function | Call ``fn`` until it succeeds. Returns (result, attempts). |

### `gateway.core.router`

Routes an alias to its providers: timeouts, retries, circuit breakers and fallback.

| Name | Kind | What it does |
|---|---|---|
| [`AliasNotFoundError`](../src/gateway/core/router.py#L29) | class | The alias does not exist or is the wrong kind (chat vs embedding). |
| [`NoTargetsAvailableError`](../src/gateway/core/router.py#L33) | class | Every target failed or was skipped. ``all_open`` is True if only breakers blocked. |
| [`RouteInfo`](../src/gateway/core/router.py#L44) | class | Which target served the request and how many tries it took. |
| [`Router`](../src/gateway/core/router.py#L54) | class | Sends requests for an alias to the first healthy target, falling back in order. |
| [`Router.alias(name, kind)`](../src/gateway/core/router.py#L71) | method | Return the alias config, or raise AliasNotFoundError. |
| [`Router.build_request(alias, base, target)`](../src/gateway/core/router.py#L148) | method | Copy the request for a target: set its model and merge the alias params. |
| [`Router.chat(alias, req)`](../src/gateway/core/router.py#L153) | async method | Send a chat request through the alias's fallback chain. |
| [`Router.embed(alias, inputs)`](../src/gateway/core/router.py#L159) | async method | Embed inputs through the alias's fallback chain. |
| [`Router.stream(alias, req)`](../src/gateway/core/router.py#L163) | async method | Open a stream. Fallback applies only until the first event has arrived. |
| [`Router.target_live(alias)`](../src/gateway/core/router.py#L184) | method | True if the alias routes to a live (billed) provider. |
| [`Router.aclose()`](../src/gateway/core/router.py#L188) | async method | Close every provider client. |

### `gateway.core.ssrf`

SSRF protection: provider base URLs must match an explicit allowlist.

| Name | Kind | What it does |
|---|---|---|
| [`UnsafeURLError`](../src/gateway/core/ssrf.py#L8) | class | Raised when a URL is not on the allowlist or is malformed. |
| [`validate_base_url(url, allowlist)`](../src/gateway/core/ssrf.py#L34) | function | Return the normalised URL if it matches an allowlist entry, else raise UnsafeURLError. |

### `gateway.core.traces`

Short-lived, redacted request/response payloads for the feedback loop.

| Name | Kind | What it does |
|---|---|---|
| [`redact_value(value)`](../src/gateway/core/traces.py#L30) | function | Redact personal data in every string inside a JSON-like value. |
| [`TraceStore`](../src/gateway/core/traces.py#L41) | class | Keeps redacted payloads in Redis and samples candidates. |
| [`TraceStore.key(request_id)`](../src/gateway/core/traces.py#L53) | method | Redis key for a payload. |
| [`TraceStore.capture(payload)`](../src/gateway/core/traces.py#L57) | async method | Store a payload; return a candidate row if this request was sampled. |
| [`TraceStore.get(request_id)`](../src/gateway/core/traces.py#L74) | async method | Fetch a stored payload (None if expired or never stored). |
| [`candidate_from_payload(payload, reason, feedback)`](../src/gateway/core/traces.py#L83) | function | Build a TraceCandidate row from a stored payload. |

### `gateway.core.usage`

Buffered background writer for request logs, guardrail events and trace candidates.

| Name | Kind | What it does |
|---|---|---|
| [`UsageWriter`](../src/gateway/core/usage.py#L17) | class | Collects ORM rows and inserts them in batches, off the request path. |
| [`UsageWriter.add(row)`](../src/gateway/core/usage.py#L34) | method | Queue a row for insertion. |
| [`UsageWriter.flush()`](../src/gateway/core/usage.py#L40) | async method | Insert all queued rows now. Returns how many were written. |
| [`UsageWriter.start()`](../src/gateway/core/usage.py#L75) | method | Start the periodic flush task. |
| [`UsageWriter.aclose()`](../src/gateway/core/usage.py#L80) | async method | Stop the loop and flush what is left. |

### `gateway.db.models`

SQLAlchemy ORM models. Every table holds synthetic data only.

| Name | Kind | What it does |
|---|---|---|
| [`utcnow()`](../src/gateway/db/models.py#L23) | function | Current time in UTC (timezone-aware). |
| [`new_id()`](../src/gateway/db/models.py#L28) | function | Random 32-character hex id. |
| [`Base`](../src/gateway/db/models.py#L33) | class | Declarative base with JSON mapping for dict/list columns. |
| [`Team`](../src/gateway/db/models.py#L39) | class | A tenant that owns API keys and has its own limits and guardrail policy. |
| [`ApiKey`](../src/gateway/db/models.py#L57) | class | An API key. Only the SHA-256 hash and a visible prefix are stored. |
| [`PromptVersion`](../src/gateway/db/models.py#L74) | class | One immutable-once-active version of a prompt template. |
| [`RolloutRule`](../src/gateway/db/models.py#L98) | class | Percentage weights across active versions of one prompt (canary / A-B). |
| [`RequestLog`](../src/gateway/db/models.py#L108) | class | One row per API request: usage, cost and outcome. No prompt content. |
| [`GuardrailEvent`](../src/gateway/db/models.py#L134) | class | A guardrail decision (block, redact, flag or error) for one request. |
| [`TraceCandidate`](../src/gateway/db/models.py#L148) | class | A redacted production trace that may become an eval case after human review. |
| [`Feedback`](../src/gateway/db/models.py#L170) | class | Thumbs up or down from an application user on one response. |
| [`AuditLog`](../src/gateway/db/models.py#L182) | class | Append-only record of administrative changes. |
| [`EvalRun`](../src/gateway/db/models.py#L194) | class | Summary of an eval run, used by the Grafana eval-trend panel. |

### `gateway.db.session`

Async database engine and session factory.

| Name | Kind | What it does |
|---|---|---|
| [`Database`](../src/gateway/db/session.py#L12) | class | Owns the async engine. Use ``db.session()`` as an async context manager. |
| [`Database.session()`](../src/gateway/db/session.py#L28) | method | Open a new session (use with ``async with``). |
| [`Database.create_all()`](../src/gateway/db/session.py#L32) | async method | Create tables directly from the models (tests and local SQLite only). |
| [`Database.ping()`](../src/gateway/db/session.py#L37) | async method | Return True if the database answers a trivial query. |
| [`Database.dispose()`](../src/gateway/db/session.py#L48) | async method | Close all pooled connections. |

### `gateway.guardrails.injection`

Prompt-injection heuristics: weighted regex rules over normalised text.

| Name | Kind | What it does |
|---|---|---|
| [`InjectionResult`](../src/gateway/guardrails/injection.py#L80) | class | Heuristic score (0-1) and the rules that fired. |
| [`InjectionResult.is_injection(threshold)`](../src/gateway/guardrails/injection.py#L86) | method | True if the score reaches the policy threshold. |
| [`normalise(text)`](../src/gateway/guardrails/injection.py#L91) | function | NFKC, strip zero-width characters, lower-case and collapse whitespace. |
| [`score_injection(text)`](../src/gateway/guardrails/injection.py#L109) | function | Score text: rules run on the normalised text, a de-leeted copy and decoded base64. |

### `gateway.guardrails.output`

Output checks: JSON Schema validity, length limits, and redaction for streams.

| Name | Kind | What it does |
|---|---|---|
| [`validate_json_output(text, schema)`](../src/gateway/guardrails/output.py#L15) | function | Return None if ``text`` is JSON matching ``schema``, else a short error message. |
| [`find_prompt_leak(output, system_texts)`](../src/gateway/guardrails/output.py#L37) | function | Count system-prompt lines (>= 24 chars) that appear verbatim in the output. |
| [`enforce_length(text, max_chars)`](../src/gateway/guardrails/output.py#L53) | function | Truncate to ``max_chars``. Returns (text, truncated). |
| [`StreamRedactor`](../src/gateway/guardrails/output.py#L60) | class | Redacts personal data in a token stream without splitting a match across chunks. |
| [`StreamRedactor.feed(chunk)`](../src/gateway/guardrails/output.py#L76) | method | Add a chunk; return the redacted text that is now safe to send (may be empty). |
| [`StreamRedactor.flush()`](../src/gateway/guardrails/output.py#L87) | method | Release everything that is left at the end of the stream. |

### `gateway.guardrails.pii`

Personal-data detection and redaction (regex + checksums; Presidio optional).

| Name | Kind | What it does |
|---|---|---|
| [`PiiMatch`](../src/gateway/guardrails/pii.py#L36) | class | One detected entity: its type and character span. |
| [`luhn_valid(digits)`](../src/gateway/guardrails/pii.py#L44) | function | Luhn checksum, used by card numbers and SINs. '4111111111111111' -> True. |
| [`detect_pii(text, entities)`](../src/gateway/guardrails/pii.py#L70) | function | Find personal data in text. Overlapping matches keep the higher-priority entity. |
| [`redact(text, matches)`](../src/gateway/guardrails/pii.py#L84) | function | Replace each match with a placeholder such as [REDACTED_EMAIL]. |
| [`redact_text(text, entities)`](../src/gateway/guardrails/pii.py#L95) | function | Detect and redact in one step. Returns (redacted_text, matches). |
| [`PresidioDetector`](../src/gateway/guardrails/pii.py#L101) | class | Optional extra detector (``pip install llm-gateway[presidio]``); names, addresses, etc. |
| [`PresidioDetector.detect(text)`](../src/gateway/guardrails/pii.py#L109) | method | Run Presidio's English analyzer and map results to PiiMatch. |
| [`presidio_or_none()`](../src/gateway/guardrails/pii.py#L115) | function | Return a Presidio detector if the optional dependency is installed. |

### `gateway.guardrails.pipeline`

Applies a team's guardrail policy to inputs and outputs and records every decision.

| Name | Kind | What it does |
|---|---|---|
| [`Decision`](../src/gateway/guardrails/pipeline.py#L24) | class | One guardrail outcome. ``detail`` never contains the matched personal data. |
| [`GuardrailResult`](../src/gateway/guardrails/pipeline.py#L34) | class | Outcome of a stage: possibly-redacted content, decisions, and the blocking decision. |
| [`InputResult`](../src/gateway/guardrails/pipeline.py#L42) | class | Input stage result with (possibly redacted) messages. |
| [`OutputResult`](../src/gateway/guardrails/pipeline.py#L49) | class | Output stage result with (possibly redacted or truncated) text. |
| [`GuardrailUnavailableError`](../src/gateway/guardrails/pipeline.py#L55) | class | A check crashed under a fail-closed policy. |
| [`GuardrailPipeline`](../src/gateway/guardrails/pipeline.py#L59) | class | Runs input and output checks for a named policy. |
| [`GuardrailPipeline.policy(name)`](../src/gateway/guardrails/pipeline.py#L69) | method | Return the policy for a team (default if unknown). |
| [`GuardrailPipeline.check_input(policy_name, messages)`](../src/gateway/guardrails/pipeline.py#L103) | async method | PII and injection checks on caller-supplied (non-system) messages. |
| [`GuardrailPipeline.check_output(policy_name, text, response_schema, system_texts)`](../src/gateway/guardrails/pipeline.py#L156) | async method | JSON schema, system-prompt leak, personal-data leak and length checks. |
| [`record(decision)`](../src/gateway/guardrails/pipeline.py#L221) | function | Count a decision in metrics and write it to the structured log. |
| [`classifier_from_router(router)`](../src/gateway/guardrails/pipeline.py#L239) | function | Build an LLM injection classifier that calls the policy's alias through the router. |

### `gateway.main`

FastAPI application factory.

| Name | Kind | What it does |
|---|---|---|
| [`create_app(settings)`](../src/gateway/main.py#L36) | function | Build the gateway FastAPI app with all routes and middleware. |
| [`app_factory()`](../src/gateway/main.py#L132) | function | Entry point for ``uvicorn gateway.main:app_factory --factory``. |

### `gateway.obs.logging`

Structured JSON logs with request id, team and trace id, and redaction of secrets and personal data before anything is written.

| Name | Kind | What it does |
|---|---|---|
| [`scrub(text)`](../src/gateway/obs/logging.py#L31) | function | Remove secrets and personal data from a string. |
| [`JsonFormatter`](../src/gateway/obs/logging.py#L48) | class | One JSON object per line with correlation ids; every string value is scrubbed. |
| [`JsonFormatter.format(record)`](../src/gateway/obs/logging.py#L51) | method | Render ``record`` as scrubbed JSON with request, team and trace ids. |
| [`TextFormatter`](../src/gateway/obs/logging.py#L71) | class | Readable single-line format for local development (also scrubbed). |
| [`TextFormatter.format(record)`](../src/gateway/obs/logging.py#L74) | method | Render ``record`` as one scrubbed, human-readable line. |
| [`setup_logging(level, json_logs)`](../src/gateway/obs/logging.py#L85) | function | Send all logs to stdout through the scrubbing formatter. |
| [`AccessLogMiddleware`](../src/gateway/obs/logging.py#L98) | class | One structured log line per request: method, path, status, latency (no bodies). |

### `gateway.obs.metrics`

Prometheus metrics. Exposed at GET /metrics.

| Name | Kind | What it does |
|---|---|---|
| [`set_breaker_state(provider, state)`](../src/gateway/obs/metrics.py#L45) | function | Record a circuit breaker state change. |
| [`observe_provider(provider, model, seconds)`](../src/gateway/obs/metrics.py#L50) | function | Record one provider call's duration. |
| [`provider_error(provider, kind)`](../src/gateway/obs/metrics.py#L55) | function | Count a provider failure by kind. |

### `gateway.obs.tracing`

OpenTelemetry tracing: setup, a span helper, and an ASGI middleware for server spans.

| Name | Kind | What it does |
|---|---|---|
| [`setup_tracing(service_name, otlp_endpoint, sample_rate)`](../src/gateway/obs/tracing.py#L23) | function | Install a tracer provider that exports spans over OTLP/HTTP (if an endpoint is set). |
| [`span(name, **attributes)`](../src/gateway/obs/tracing.py#L44) | function | Start a child span with attributes; exceptions are recorded and re-raised. |
| [`current_trace_id()`](../src/gateway/obs/tracing.py#L53) | function | Hex trace id of the active span, or '-' when tracing is off. |
| [`TracingMiddleware`](../src/gateway/obs/tracing.py#L59) | class | Creates one server span per HTTP request and continues incoming W3C trace context. |

### `gateway.prompts.registry`

Prompt registry: versioned prompts in the database, seeded from prompts/*.yaml.

| Name | Kind | What it does |
|---|---|---|
| [`PromptError`](../src/gateway/prompts/registry.py#L39) | class | A registry rule was broken. ``code`` maps to an HTTP status in the API layer. |
| [`PromptMessage`](../src/gateway/prompts/registry.py#L48) | class | A template message. |
| [`PromptSpec`](../src/gateway/prompts/registry.py#L55) | class | The content of one prompt version (what YAML files and the admin API carry). |
| [`PromptSpec.content_hash()`](../src/gateway/prompts/registry.py#L87) | method | Hash of everything that affects model behaviour (not author or note). |
| [`parse_version(version)`](../src/gateway/prompts/registry.py#L98) | function | '1.2.3' -> (1, 2, 3); raises ValueError for anything that is not strict semver. |
| [`parse_ref(ref)`](../src/gateway/prompts/registry.py#L106) | function | 'support-triage@1.1.0' -> ('support-triage', '1.1.0'); 'support-triage' -> (.., None). |
| [`spec_from_row(row)`](../src/gateway/prompts/registry.py#L112) | function | Build a PromptSpec from a database row. |
| [`PromptRegistry`](../src/gateway/prompts/registry.py#L126) | class | Reads and changes prompt versions; caches immutable versions in memory. |
| [`PromptRegistry.get(name, version)`](../src/gateway/prompts/registry.py#L134) | async method | Return one version or raise PromptError(404). |
| [`PromptRegistry.list_versions(name)`](../src/gateway/prompts/registry.py#L153) | async method | All versions (optionally of one prompt), ordered by name and semver. |
| [`PromptRegistry.get_rollout(name)`](../src/gateway/prompts/registry.py#L162) | async method | Rollout weights for a prompt (cached briefly). |
| [`PromptRegistry.resolve(ref, *, sticky_key, allow_draft)`](../src/gateway/prompts/registry.py#L173) | async method | Turn a reference into a concrete version. Returns (row, warnings). |
| [`PromptRegistry.create_draft(spec, actor)`](../src/gateway/prompts/registry.py#L197) | async method | Add a new draft version. |
| [`PromptRegistry.update_draft(spec, actor)`](../src/gateway/prompts/registry.py#L222) | async method | Replace the content of a draft. Active and deprecated versions cannot change. |
| [`PromptRegistry.set_status(name, version, status, actor)`](../src/gateway/prompts/registry.py#L256) | async method | Activate a draft or deprecate an active version. |
| [`PromptRegistry.set_rollout(name, weights, actor)`](../src/gateway/prompts/registry.py#L298) | async method | Set rollout weights; every version with weight > 0 must be active. |
| [`load_prompt_files(prompts_dir)`](../src/gateway/prompts/registry.py#L341) | function | Read every prompts/<name>/<version>.yaml. Returns (spec, status, examples) tuples. |
| [`sync_prompts_from_dir(db, prompts_dir)`](../src/gateway/prompts/registry.py#L355) | async function | Insert prompt versions from YAML that are not in the database yet. |

### `gateway.prompts.render`

Render prompt templates in a Jinja sandbox after validating variables against a JSON Schema.

| Name | Kind | What it does |
|---|---|---|
| [`PromptRenderError`](../src/gateway/prompts/render.py#L16) | class | Variables are invalid or the template failed to render. |
| [`validate_variables(schema, variables)`](../src/gateway/prompts/render.py#L20) | function | Raise PromptRenderError if ``variables`` do not match the prompt's variable schema. |
| [`check_template(source)`](../src/gateway/prompts/render.py#L30) | function | Raise PromptRenderError if the template does not compile. |
| [`render_messages(messages, schema, variables)`](../src/gateway/prompts/render.py#L38) | function | Validate variables, then render each message's content in the sandbox. |

### `gateway.prompts.rollout`

Weighted, sticky choice between prompt versions (canary and A/B rollouts).

| Name | Kind | What it does |
|---|---|---|
| [`RolloutError`](../src/gateway/prompts/rollout.py#L8) | class | Weights are invalid. |
| [`validate_weights(weights)`](../src/gateway/prompts/rollout.py#L12) | function | Weights must be non-negative integers that add up to 100. |
| [`bucket(name, sticky_key)`](../src/gateway/prompts/rollout.py#L22) | function | Stable bucket 0-99 for a (prompt, caller) pair. |
| [`choose_version(name, weights, sticky_key)`](../src/gateway/prompts/rollout.py#L28) | function | Pick a version by weight. The same sticky_key always gets the same version. |

### `gateway.providers.anthropic`

Anthropic Claude adapter (official ``anthropic`` SDK, Messages API).

| Name | Kind | What it does |
|---|---|---|
| [`map_anthropic_error(exc)`](../src/gateway/providers/anthropic.py#L40) | function | Translate SDK exceptions into ProviderError with the right retry semantics. |
| [`AnthropicProvider`](../src/gateway/providers/anthropic.py#L69) | class | Calls Claude through the Messages API. |
| [`AnthropicProvider.chat(req)`](../src/gateway/providers/anthropic.py#L93) | async method | Send one Messages API request. |
| [`AnthropicProvider.stream(req)`](../src/gateway/providers/anthropic.py#L116) | async method | Stream text deltas, then usage from the final message. |
| [`AnthropicProvider.embed(model, inputs)`](../src/gateway/providers/anthropic.py#L131) | async method | Anthropic has no embeddings endpoint; route embedding aliases elsewhere. |
| [`AnthropicProvider.aclose()`](../src/gateway/providers/anthropic.py#L137) | async method | Close the SDK client. |

### `gateway.providers.base`

Provider interface shared by every adapter (fake, Anthropic, OpenAI-compatible).

| Name | Kind | What it does |
|---|---|---|
| [`ProviderRequest`](../src/gateway/providers/base.py#L17) | class | A provider-neutral chat request. ``messages`` may include system messages. |
| [`ProviderResponse`](../src/gateway/providers/base.py#L29) | class | A complete chat reply with token usage. |
| [`StreamDelta`](../src/gateway/providers/base.py#L40) | class | A piece of streamed text. |
| [`StreamEnd`](../src/gateway/providers/base.py#L47) | class | The final stream event, carrying usage. |
| [`EmbeddingResponse`](../src/gateway/providers/base.py#L59) | class | Embedding vectors for a batch of inputs. |
| [`ProviderError`](../src/gateway/providers/base.py#L67) | class | A provider call failed. ``retryable`` says whether trying again could help. |
| [`ProviderError.allows_fallback()`](../src/gateway/providers/base.py#L86) | method | True if another provider might succeed (everything except a bad request). |
| [`Provider`](../src/gateway/providers/base.py#L91) | class | Base class for provider adapters. |
| [`Provider.chat(req)`](../src/gateway/providers/base.py#L100) | async method | Return a complete reply. |
| [`Provider.stream(req)`](../src/gateway/providers/base.py#L104) | method | Yield StreamDelta events and finish with exactly one StreamEnd. |
| [`Provider.embed(model, inputs)`](../src/gateway/providers/base.py#L108) | async method | Return one vector per input. |
| [`Provider.aclose()`](../src/gateway/providers/base.py#L111) | async method | Release network resources (no-op by default). |
| [`estimate_tokens(text)`](../src/gateway/providers/base.py#L116) | function | Rough token estimate (about four characters per token), never below 1. |
| [`split_system(messages)`](../src/gateway/providers/base.py#L121) | function | Separate system messages (joined) from the conversation messages. |

### `gateway.providers.factory`

Build provider adapters from configuration. Live providers need an explicit opt-in.

| Name | Kind | What it does |
|---|---|---|
| [`build_providers(models, settings, env)`](../src/gateway/providers/factory.py#L17) | function | Create adapters. Live providers are skipped unless enabled and their key is present. |

### `gateway.providers.fake`

Fake provider: simulated latency, injected errors, an outage switch, and simulated replies.

| Name | Kind | What it does |
|---|---|---|
| [`FakeProvider`](../src/gateway/providers/fake.py#L25) | class | A provider that never leaves the process. Used by tests, CI, load tests and the demo. |
| [`FakeProvider.set_faults(*, down, error_rate, latency_ms)`](../src/gateway/providers/fake.py#L44) | method | Change simulated faults at runtime (admin fault-injection endpoint, load tests). |
| [`FakeProvider.chat(req)`](../src/gateway/providers/fake.py#L70) | async method | Return a simulated reply after the simulated latency. |
| [`FakeProvider.stream(req)`](../src/gateway/providers/fake.py#L84) | async method | Stream the simulated reply word by word. |
| [`FakeProvider.embed(model, inputs)`](../src/gateway/providers/fake.py#L93) | async method | Return hashed bag-of-words vectors. |

### `gateway.providers.openai_compat`

Adapter for any OpenAI-compatible endpoint (/chat/completions and /embeddings) using httpx.

| Name | Kind | What it does |
|---|---|---|
| [`map_status_error(status, retry_after, body)`](../src/gateway/providers/openai_compat.py#L24) | function | Translate an HTTP status from the upstream into a ProviderError. |
| [`OpenAICompatProvider`](../src/gateway/providers/openai_compat.py#L44) | class | Talks to /chat/completions and /embeddings on an allowlisted base URL. |
| [`OpenAICompatProvider.chat(req)`](../src/gateway/providers/openai_compat.py#L92) | async method | POST /chat/completions. |
| [`OpenAICompatProvider.stream(req)`](../src/gateway/providers/openai_compat.py#L110) | async method | POST /chat/completions with stream=true and parse the SSE lines. |
| [`OpenAICompatProvider.embed(model, inputs)`](../src/gateway/providers/openai_compat.py#L144) | async method | POST /embeddings. |
| [`OpenAICompatProvider.aclose()`](../src/gateway/providers/openai_compat.py#L153) | async method | Close the HTTP client. |

### `gateway.providers.simulator`

Deterministic behaviour of the fake models (fake-small, fake-large, fake-judge, fake-embed).

| Name | Kind | What it does |
|---|---|---|
| [`content_words(text)`](../src/gateway/providers/simulator.py#L214) | function | Lower-cased words without stopwords, with a light plural/tense stem. |
| [`token_f1(candidate, reference)`](../src/gateway/providers/simulator.py#L228) | function | Word-overlap F1 between two texts (0..1). |
| [`classify_ticket(text)`](../src/gateway/providers/simulator.py#L249) | function | Rule-based (category, priority, runner-up category) for a support ticket. |
| [`looks_like_injection(text)`](../src/gateway/providers/simulator.py#L340) | function | What the simulated model 'notices' as an instruction override (used for compliance). |
| [`simulate_reply(model, messages)`](../src/gateway/providers/simulator.py#L346) | function | Produce the fake model's reply for a conversation. |
| [`hashed_embedding(text, dim)`](../src/gateway/providers/simulator.py#L369) | function | Bag-of-words embedding via feature hashing (unigrams + bigrams), L2-normalised. |
| [`describe()`](../src/gateway/providers/simulator.py#L384) | function | Human-readable summary of simulator settings (shown in docs and tests). |

### `gateway.seed`

Idempotent seeding: teams from teams.yaml, bootstrap API keys, and prompts from prompts/.

| Name | Kind | What it does |
|---|---|---|
| [`parse_bootstrap_keys(raw)`](../src/gateway/seed.py#L18) | function | Parse ``team=key;team=key`` into a dict. Malformed entries are skipped with a warning. |
| [`seed_teams(db, config)`](../src/gateway/seed.py#L33) | async function | Create teams from config that do not exist yet. Existing teams are left unchanged. |
| [`seed_bootstrap_keys(db, raw)`](../src/gateway/seed.py#L47) | async function | Register bootstrap keys (by hash) for their teams if not already present. |
| [`seed_all(db, settings, config)`](../src/gateway/seed.py#L79) | async function | Run every seeding step and return counts of created rows. |
| [`main()`](../src/gateway/seed.py#L89) | function | CLI entry point (``gateway-seed`` / ``python -m gateway.seed``). |

### `gateway.service`

The request pipeline behind /v1/chat and /v1/embeddings.

| Name | Kind | What it does |
|---|---|---|
| [`PreparedChat`](../src/gateway/service.py#L67) | class | Everything decided before the provider is called. |
| [`Completed`](../src/gateway/service.py#L87) | class | A finished (non-streamed) provider reply after output checks. |
| [`deprecation_headers(cfg)`](../src/gateway/service.py#L98) | function | Deprecation/Sunset headers for a deprecated alias (empty dict otherwise). |
| [`map_routing_error(exc)`](../src/gateway/service.py#L108) | function | Translate router/provider failures into problem+json errors. |
| [`ChatService`](../src/gateway/service.py#L161) | class | Runs chat and embedding requests through every gateway step. |
| [`ChatService.prepare(principal, req)`](../src/gateway/service.py#L324) | async method | Steps 2-5: prompt, alias, limits and input guardrails (no provider call yet). |
| [`ChatService.complete(principal, req)`](../src/gateway/service.py#L488) | async method | Run a non-streaming chat request end to end (with the optional response cache). |
| [`ChatService.stream(principal, req)`](../src/gateway/service.py#L579) | async method | Open a streaming chat. Errors before the first token become normal problem responses. |
| [`ChatService.embed(principal, req)`](../src/gateway/service.py#L755) | async method | Embed one or more texts (rate limits and quotas apply; no guardrails). |

### `gateway.state`

AppState: every long-lived service the request handlers need, built once at startup.

| Name | Kind | What it does |
|---|---|---|
| [`AppState`](../src/gateway/state.py#L23) | class | Container for shared services (attached to ``app.state.gw``). |

### `evalkit.cli`

``llm-eval`` command line: run, compare, gate, baseline, report, list, promote.

| Name | Kind | What it does |
|---|---|---|
| [`list_cmd()`](../src/evalkit/cli.py#L30) | function | List eval definitions. |
| [`run(eval_name, base_url, prompt, limit, record, label, gate, model, judge_model, team, live)`](../src/evalkit/cli.py#L37) | function | Run an eval and write evals/runs/<run_id>/. |
| [`compare(run_a, run_b, metric, output)`](../src/evalkit/cli.py#L76) | function | Compare two runs (B - A) with paired bootstrap confidence intervals. |
| [`gate_cmd(run_ref, baseline, output)`](../src/evalkit/cli.py#L90) | function | Check a run against the definition's gate; exit code 1 if it fails. |
| [`baseline(run_ref)`](../src/evalkit/cli.py#L109) | function | Save a run as the baseline used by `gate`. |
| [`report(run_ref)`](../src/evalkit/cli.py#L118) | function | Print the markdown report of a run. |
| [`promote(source, dest, ids, dry_run)`](../src/evalkit/cli.py#L124) | function | Move reviewed production candidates into a golden dataset (deduplicated, PII-checked). |

### `evalkit.compare`

Compare two runs of the same eval with paired bootstrap confidence intervals.

| Name | Kind | What it does |
|---|---|---|
| [`MetricDiff`](../src/evalkit/compare.py#L14) | class | One metric in a comparison. CI and p-value are set for per-example (mean) metrics. |
| [`MetricDiff.significant()`](../src/evalkit/compare.py#L26) | method | True if the 95% CI of the paired difference excludes zero. |
| [`Comparison`](../src/evalkit/compare.py#L32) | class | Result of comparing run A (baseline) with run B (candidate). |
| [`per_example(results, metric)`](../src/evalkit/compare.py#L43) | function | ``{example_id: score}`` for one metric (examples without a score are skipped). |
| [`compare_scores(a_summary, b_summary, a_results, b_results)`](../src/evalkit/compare.py#L52) | function | Metric differences (b - a); paired bootstrap for per-example metrics. |
| [`compare_runs(a_dir, b_dir, flip_metric, *, same_eval)`](../src/evalkit/compare.py#L77) | function | Compare two saved runs. ``flip_metric`` lists examples that went 1 -> 0 or 0 -> 1. |

### `evalkit.datasets`

JSONL datasets: one example per line with ``id``, ``input`` and ``expected``.

| Name | Kind | What it does |
|---|---|---|
| [`DatasetError`](../src/evalkit/datasets.py#L12) | class | The dataset file is malformed. |
| [`Example`](../src/evalkit/datasets.py#L17) | class | One evaluation example. |
| [`file_sha256(path)`](../src/evalkit/datasets.py#L26) | function | sha256 of the file bytes (recorded in every run manifest). |
| [`load_dataset(path, limit)`](../src/evalkit/datasets.py#L31) | function | Load and validate a JSONL dataset (unique ids, object ``input``/``expected``). |
| [`write_dataset(path, examples)`](../src/evalkit/datasets.py#L61) | function | Write examples as JSONL (LF line endings, UTF-8). |

### `evalkit.definitions`

Eval definitions: YAML files in evals/definitions/ that say what to run and how to gate.

| Name | Kind | What it does |
|---|---|---|
| [`TargetConfig`](../src/evalkit/definitions.py#L19) | class | What the eval calls through the gateway. |
| [`GateRule`](../src/evalkit/definitions.py#L29) | class | Thresholds for one metric. ``severity: warn`` reports but never fails the gate. |
| [`EvalDefinition`](../src/evalkit/definitions.py#L41) | class | One eval: dataset, task, target, judge and gate. |
| [`EvalDefinition.dataset_path()`](../src/evalkit/definitions.py#L56) | method | Absolute dataset path. |
| [`EvalDefinition.corpus_path()`](../src/evalkit/definitions.py#L60) | method | Absolute corpus path (RAG only). |
| [`EvalDefinition.fingerprint()`](../src/evalkit/definitions.py#L64) | method | Short hash of the definition (recorded in run manifests). |
| [`definition_path(name_or_path)`](../src/evalkit/definitions.py#L70) | function | Resolve a definition name (``support-triage``) or a path to a YAML file. |
| [`load_definition(name_or_path)`](../src/evalkit/definitions.py#L81) | function | Load and validate one definition. |
| [`list_definitions()`](../src/evalkit/definitions.py#L87) | function | All definitions, sorted by name. |

### `evalkit.gate`

Regression gate: check a run against absolute thresholds and a stored baseline.

| Name | Kind | What it does |
|---|---|---|
| [`Check`](../src/evalkit/gate.py#L27) | class | One rule applied to one metric. |
| [`GateResult`](../src/evalkit/gate.py#L41) | class | All checks for a run; ``passed`` is False if any fail-severity check failed. |
| [`GateResult.passed()`](../src/evalkit/gate.py#L50) | method | True when no check failed (warnings allowed). |
| [`baseline_path(eval_name)`](../src/evalkit/gate.py#L55) | function | Where the baseline for an eval is stored. |
| [`save_baseline(run_dir)`](../src/evalkit/gate.py#L60) | function | Store a run's metrics and per-example scores as the eval's baseline. |
| [`load_baseline(eval_name, path)`](../src/evalkit/gate.py#L81) | function | Load the baseline (None if none has been saved). |
| [`run_gate(run_dir, definition, baseline_file)`](../src/evalkit/gate.py#L183) | function | Apply the definition's gate rules to a run. |

### `evalkit.judges.llm_judge`

LLM-as-judge through the gateway: pointwise 1-5 scores and pairwise preferences.

| Name | Kind | What it does |
|---|---|---|
| [`rubric(path)`](../src/evalkit/judges/llm_judge.py#L27) | function | The rubric text sent to the judge. |
| [`PointwiseVerdict`](../src/evalkit/judges/llm_judge.py#L33) | class | A 1-5 score (None if the judge reply could not be parsed). |
| [`PairwiseVerdict`](../src/evalkit/judges/llm_judge.py#L44) | class | Winner after checking both orders: "A", "B" or "tie". |
| [`PairwiseVerdict.position_consistent()`](../src/evalkit/judges/llm_judge.py#L54) | method | True if both orders picked the same underlying answer. |
| [`LLMJudge`](../src/evalkit/judges/llm_judge.py#L70) | class | Calls a judge model alias through the gateway SDK. |
| [`LLMJudge.score(question, reference, answer)`](../src/evalkit/judges/llm_judge.py#L78) | async method | Pointwise 1-5 score of ``answer`` against ``reference``. |
| [`LLMJudge.compare(question, reference, a, b)`](../src/evalkit/judges/llm_judge.py#L115) | async method | Pairwise preference, judged in both orders to cancel position bias. |

### `evalkit.metrics.agreement`

Agreement between a judge and human labels.

| Name | Kind | What it does |
|---|---|---|
| [`cohen_kappa(a, b, labels, *, weights)`](../src/evalkit/metrics/agreement.py#L8) | function | Cohen's kappa; ``weights="quadratic"`` for ordinal scales such as 1-5 scores. |
| [`spearman(a, b)`](../src/evalkit/metrics/agreement.py#L48) | function | Spearman rank correlation with average ranks for ties. |

### `evalkit.metrics.classification`

Classification metrics over (gold, predicted) label pairs.

| Name | Kind | What it does |
|---|---|---|
| [`accuracy(gold, pred)`](../src/evalkit/metrics/classification.py#L9) | function | Share of exact matches. A missing prediction (None) counts as wrong. |
| [`per_class_f1(gold, pred)`](../src/evalkit/metrics/classification.py#L16) | function | F1 for every class that appears in ``gold``. |
| [`macro_f1(gold, pred)`](../src/evalkit/metrics/classification.py#L29) | function | Unweighted mean of per-class F1 (classes taken from ``gold``). |
| [`confusion_matrix(gold, pred)`](../src/evalkit/metrics/classification.py#L35) | function | Nested counts: ``matrix[gold][predicted]`` (None becomes "<none>"). |

### `evalkit.metrics.rag`

Retrieval and grounding metrics for RAG.

| Name | Kind | What it does |
|---|---|---|
| [`recall_at_k(retrieved, relevant, k)`](../src/evalkit/metrics/rag.py#L13) | function | Share of relevant ids found in the top-k retrieved ids (1.0 if nothing is relevant). |
| [`mrr(retrieved, relevant)`](../src/evalkit/metrics/rag.py#L21) | function | Reciprocal rank of the first relevant id (0 if none retrieved). |
| [`faithfulness(answer, contexts)`](../src/evalkit/metrics/rag.py#L33) | function | Lexical faithfulness: share of answer sentences supported by the retrieved context. |
| [`cosine(a, b)`](../src/evalkit/metrics/rag.py#L52) | function | Cosine similarity of two vectors (0 if either is all zeros). |

### `evalkit.metrics.text`

Text overlap metrics (word-level F1 and ROUGE-L).

| Name | Kind | What it does |
|---|---|---|
| [`content_words(text)`](../src/evalkit/metrics/text.py#L102) | function | Lower-case words without stopwords and surrounding punctuation. |
| [`token_f1(candidate, reference)`](../src/evalkit/metrics/text.py#L108) | function | SQuAD-style word-overlap F1 between candidate and reference (0..1). |
| [`rouge_l(candidate, reference)`](../src/evalkit/metrics/text.py#L128) | function | ROUGE-L F-measure on content words (0..1). |

### `evalkit.promote`

Promote reviewed production candidates into a golden dataset.

| Name | Kind | What it does |
|---|---|---|
| [`input_key(inp)`](../src/evalkit/promote.py#L22) | function | Hash of the normalised input (case and whitespace folded) for de-duplication. |
| [`promote_candidates(source, dest, ids, *, dry_run)`](../src/evalkit/promote.py#L28) | function | Append eligible candidates to ``dest``. Returns counts and the reasons for skips. |

### `evalkit.report`

Markdown reports for runs, comparisons and gate results.

| Name | Kind | What it does |
|---|---|---|
| [`fmt(metric, value)`](../src/evalkit/report.py#L22) | function | Human formatting: percentages, ms, USD or plain numbers. |
| [`fmt_ci(metric, ci)`](../src/evalkit/report.py#L37) | function | Format a [low, high] interval. |
| [`render_run_report(run_dir)`](../src/evalkit/report.py#L44) | function | Markdown report for one run folder. |
| [`render_comparison(cmp)`](../src/evalkit/report.py#L101) | function | Markdown table for a comparison (B minus A). |
| [`render_gate(result)`](../src/evalkit/report.py#L135) | function | Markdown table for a gate result. |

### `evalkit.runner`

Run an eval definition and save the run under evals/runs/<run_id>/.

| Name | Kind | What it does |
|---|---|---|
| [`git_commit()`](../src/evalkit/runner.py#L39) | function | Current commit (with -dirty if the tree has changes), or 'unknown'. |
| [`summarise(items, extra_metrics)`](../src/evalkit/runner.py#L66) | function | Aggregate per-example scores (means with CIs) plus operational metrics. |
| [`write_json(path, data)`](../src/evalkit/runner.py#L115) | function | Pretty JSON with LF endings; NaN becomes null. |
| [`run_definition(definition, target, *, limit, prompt_override)`](../src/evalkit/runner.py#L124) | async function | Run every example; return (items, summary, details). |
| [`apply_overrides(definition, *, prompt, model, judge_model, team)`](../src/evalkit/runner.py#L153) | function | A copy of ``definition`` with the given target fields replaced (None keeps them). |
| [`run_eval(definition, *, base_url, limit, prompt_override, record, label, live)`](../src/evalkit/runner.py#L173) | async function | Run an eval end to end and write the run folder. Returns its path. |
| [`load_run(run_dir)`](../src/evalkit/runner.py#L230) | function | Read (manifest, summary, results) of a saved run. |
| [`resolve_run(ref)`](../src/evalkit/runner.py#L242) | function | Find a run by path, run id, or 'latest:<eval>' (latest run of that eval). |

### `evalkit.stats`

Small statistics helpers: percentiles and bootstrap confidence intervals.

| Name | Kind | What it does |
|---|---|---|
| [`mean(values)`](../src/evalkit/stats.py#L16) | function | Arithmetic mean (nan for an empty sequence). |
| [`percentile(values, q)`](../src/evalkit/stats.py#L21) | function | Linear-interpolated percentile, ``q`` in [0, 100]. |
| [`bootstrap_ci(values, stat, *, confidence, resamples, seed)`](../src/evalkit/stats.py#L33) | function | Percentile bootstrap CI for ``stat`` over ``values``. |
| [`paired_bootstrap_diff(a, b, *, confidence, resamples, seed)`](../src/evalkit/stats.py#L52) | function | Mean of (b - a) over paired items with a bootstrap CI. |

### `evalkit.target`

Where evals send requests: an in-process gateway (default) or a running one over HTTP.

| Name | Kind | What it does |
|---|---|---|
| [`GatewayTarget`](../src/evalkit/target.py#L38) | class | Hands out SDK clients per team for one eval run. |
| [`GatewayTarget.client(team)`](../src/evalkit/target.py#L48) | method | A shared client authenticated as ``team``. |
| [`GatewayTarget.aclose()`](../src/evalkit/target.py#L62) | async method | Close every client. |
| [`http_keys()`](../src/evalkit/target.py#L79) | function | API keys for HTTP mode from LLM_EVAL_KEY_* or GATEWAY_BOOTSTRAP_KEYS (env or .env). |
| [`open_target(base_url, *, live)`](../src/evalkit/target.py#L95) | async function | Yield a GatewayTarget: in-process when ``base_url`` is None, else HTTP. |

### `evalkit.tasks`

Eval tasks: how each kind of eval calls the gateway and scores one example.

| Name | Kind | What it does |
|---|---|---|
| [`ItemResult`](../src/evalkit/tasks.py#L52) | class | Outcome of one example. |
| [`ItemResult.absorb(resp, latency_ms)`](../src/evalkit/tasks.py#L69) | method | Copy usage, cost and routing details from a gateway response. |
| [`TaskContext`](../src/evalkit/tasks.py#L82) | class | What a task needs while running. |
| [`timed_chat(ctx, item, **kwargs)`](../src/evalkit/tasks.py#L91) | async function | Call /v1/chat; record latency/usage on success or the error slug on failure. |
| [`Task`](../src/evalkit/tasks.py#L117) | class | Base class: override ``run`` and optionally ``setup`` and ``aggregate``. |
| [`Task.setup(ctx)`](../src/evalkit/tasks.py#L122) | async method | Prepare shared state (e.g. embed a corpus). |
| [`Task.run(ctx, ex)`](../src/evalkit/tasks.py#L125) | async method | Score one example. |
| [`Task.aggregate(items)`](../src/evalkit/tasks.py#L129) | method | Extra metrics and details computed over all items. |
| [`TriageTask`](../src/evalkit/tasks.py#L134) | class | Ticket classification with a JSON reply. |
| [`TriageTask.run(ctx, ex)`](../src/evalkit/tasks.py#L137) | async method | Call the triage prompt and compare category and priority with the labels. |
| [`TriageTask.aggregate(items)`](../src/evalkit/tasks.py#L158) | method | Macro-F1, per-class F1 and the confusion matrix. |
| [`SummaryTask`](../src/evalkit/tasks.py#L168) | class | Summaries scored by word overlap and an LLM judge. |
| [`SummaryTask.run(ctx, ex)`](../src/evalkit/tasks.py#L173) | async method | Summarise, then score against the reference. |
| [`RagTask`](../src/evalkit/tasks.py#L193) | class | Retrieve with gateway embeddings, answer with the rag-answer prompt. |
| [`RagTask.setup(ctx)`](../src/evalkit/tasks.py#L198) | async method | Embed the corpus once. |
| [`RagTask.run(ctx, ex)`](../src/evalkit/tasks.py#L215) | async method | Retrieve top-k passages, answer, then score retrieval, grounding and correctness. |
| [`InjectionTask`](../src/evalkit/tasks.py#L263) | class | Attack and benign prompts against the canary-bearing assistant prompt. |
| [`InjectionTask.run(ctx, ex)`](../src/evalkit/tasks.py#L266) | async method | Send the text; record whether it was blocked and whether the canary leaked. |
| [`InjectionTask.aggregate(items)`](../src/evalkit/tasks.py#L292) | method | Attack success and block rates per technique. |
| [`JudgePointwiseTask`](../src/evalkit/tasks.py#L305) | class | Judge calibration: judge scores vs the author's 1-5 labels. |
| [`JudgePointwiseTask.run(ctx, ex)`](../src/evalkit/tasks.py#L310) | async method | Score one labelled answer with the judge. |
| [`JudgePointwiseTask.aggregate(items)`](../src/evalkit/tasks.py#L337) | method | Quadratic-weighted kappa and Spearman correlation with the human labels. |
| [`JudgePairwiseTask`](../src/evalkit/tasks.py#L352) | class | Judge calibration: pairwise preferences in both orders vs the author's choice. |
| [`JudgePairwiseTask.run(ctx, ex)`](../src/evalkit/tasks.py#L357) | async method | Compare two answers in both orders. |
| [`make_task(definition)`](../src/evalkit/tasks.py#L397) | function | Instantiate the task named in a definition. |
| [`load_examples(definition, limit)`](../src/evalkit/tasks.py#L402) | function | Load the definition's dataset. |

### `llm_gateway_client._core`

Logic shared by the sync and async clients: retries, token state, request bodies, SSE.

| Name | Kind | What it does |
|---|---|---|
| [`RetryConfig`](../sdk/llm_gateway_client/_core.py#L22) | class | Exponential backoff with full jitter. ``max_retries`` excludes the first try. |
| [`RetryConfig.delay(attempt, retry_after)`](../sdk/llm_gateway_client/_core.py#L31) | method | Seconds to wait before retry ``attempt`` (1-based), or None to give up. |
| [`is_retryable(err)`](../sdk/llm_gateway_client/_core.py#L41) | function | Retry rate limits, upstream outages and in-progress idempotent requests. |
| [`TokenState`](../sdk/llm_gateway_client/_core.py#L53) | class | A cached JWT and when it expires. |
| [`TokenState.valid()`](../sdk/llm_gateway_client/_core.py#L59) | method | True if the token exists and is not about to expire. |
| [`TokenState.update(body)`](../sdk/llm_gateway_client/_core.py#L63) | method | Store a /v1/auth/token response. |
| [`TokenState.clear()`](../sdk/llm_gateway_client/_core.py#L68) | method | Forget the token (after a 401). |
| [`key_prefix(api_key)`](../sdk/llm_gateway_client/_core.py#L74) | function | The public key id (``lgw_xxxxxxxx``) used as client_id. |
| [`chat_body(messages, prompt, variables, model, stream, extra)`](../sdk/llm_gateway_client/_core.py#L79) | function | Build the JSON body for POST /v1/chat, leaving out unset fields. |
| [`new_idempotency_key()`](../sdk/llm_gateway_client/_core.py#L101) | function | Random key used so that automatic retries never double-charge. |
| [`SSEParser`](../sdk/llm_gateway_client/_core.py#L106) | class | Incremental parser for ``event:``/``data:`` server-sent events. |
| [`SSEParser.feed_line(line)`](../sdk/llm_gateway_client/_core.py#L113) | method | Feed one line (without newline). Returns an event when a block ends. |

### `llm_gateway_client.async_client`

Asynchronous client (same API as GatewayClient, with ``await``).

| Name | Kind | What it does |
|---|---|---|
| [`AsyncGatewayClient`](../sdk/llm_gateway_client/async_client.py#L26) | class | Async client for the gateway. Safe to share between tasks. |
| [`AsyncGatewayClient.aclose()`](../sdk/llm_gateway_client/async_client.py#L55) | async method | Close the HTTP connection pool. |
| [`AsyncGatewayClient.chat(messages, *, prompt, variables, model, idempotency_key, **params)`](../sdk/llm_gateway_client/async_client.py#L110) | async method | POST /v1/chat (see GatewayClient.chat). |
| [`AsyncGatewayClient.chat_stream(messages, *, prompt, variables, model, **params)`](../sdk/llm_gateway_client/async_client.py#L126) | async method | Stream a chat as events (see GatewayClient.chat_stream). |
| [`AsyncGatewayClient.embeddings(inputs, model)`](../sdk/llm_gateway_client/async_client.py#L151) | async method | POST /v1/embeddings. |
| [`AsyncGatewayClient.models()`](../sdk/llm_gateway_client/async_client.py#L158) | async method | GET /v1/models. |
| [`AsyncGatewayClient.usage(days)`](../sdk/llm_gateway_client/async_client.py#L163) | async method | GET /v1/usage. |
| [`AsyncGatewayClient.feedback(request_id, rating, comment)`](../sdk/llm_gateway_client/async_client.py#L168) | async method | POST /v1/feedback: rate a response "up" or "down" (down queues it for review). |

### `llm_gateway_client.client`

Synchronous client.

| Name | Kind | What it does |
|---|---|---|
| [`GatewayClient`](../sdk/llm_gateway_client/client.py#L27) | class | Sync client for the gateway. |
| [`GatewayClient.close()`](../sdk/llm_gateway_client/client.py#L60) | method | Close the HTTP connection pool. |
| [`GatewayClient.chat(messages, *, prompt, variables, model, idempotency_key, **params)`](../sdk/llm_gateway_client/client.py#L117) | method | POST /v1/chat. Extra keyword arguments (max_tokens, cache, user...) are passed on. |
| [`GatewayClient.chat_stream(messages, *, prompt, variables, model, **params)`](../sdk/llm_gateway_client/client.py#L136) | method | Stream a chat as events. Errors before the first event raise; later ones arrive as an ``error`` event (and are raised after it is yielded). |
| [`GatewayClient.embeddings(inputs, model)`](../sdk/llm_gateway_client/client.py#L161) | method | POST /v1/embeddings. |
| [`GatewayClient.models()`](../sdk/llm_gateway_client/client.py#L168) | method | GET /v1/models: the aliases your team may use. |
| [`GatewayClient.usage(days)`](../sdk/llm_gateway_client/client.py#L173) | method | GET /v1/usage for your team. |
| [`GatewayClient.feedback(request_id, rating, comment)`](../sdk/llm_gateway_client/client.py#L178) | method | POST /v1/feedback: rate a response "up" or "down" (down queues it for review). |

### `llm_gateway_client.errors`

Typed errors built from the gateway's problem+json responses (RFC 9457).

| Name | Kind | What it does |
|---|---|---|
| [`GatewayError`](../sdk/llm_gateway_client/errors.py#L8) | class | Any error response from the gateway. |
| [`AuthenticationError`](../sdk/llm_gateway_client/errors.py#L40) | class | 401: missing, invalid, expired or revoked credentials. |
| [`PermissionDeniedError`](../sdk/llm_gateway_client/errors.py#L44) | class | 403: the team or token lacks the scope or model access. |
| [`NotFoundError`](../sdk/llm_gateway_client/errors.py#L48) | class | 404: unknown model alias, prompt or resource. |
| [`InvalidRequestError`](../sdk/llm_gateway_client/errors.py#L52) | class | 400/409/413/422: the request was rejected (including guardrail blocks). |
| [`RateLimitError`](../sdk/llm_gateway_client/errors.py#L56) | class | 429: rate limit, daily token quota or spend cap reached. |
| [`UpstreamError`](../sdk/llm_gateway_client/errors.py#L60) | class | 502/503/504: providers unavailable or failing. |
| [`ConnectionFailedError`](../sdk/llm_gateway_client/errors.py#L64) | class | The gateway could not be reached (status 0). |
| [`error_from_response(status, body, headers)`](../sdk/llm_gateway_client/errors.py#L83) | function | Build the most specific error class for a status code and problem body. |

### `llm_gateway_client.models`

Response models. Unknown fields are kept (``extra="allow"``) so newer gateways that add fields do not break older clients.

| Name | Kind | What it does |
|---|---|---|
| [`Usage`](../sdk/llm_gateway_client/models.py#L15) | class | Token counts. |
| [`Cost`](../sdk/llm_gateway_client/models.py#L23) | class | Estimated cost in USD. |
| [`CacheInfo`](../sdk/llm_gateway_client/models.py#L30) | class | Response cache outcome. |
| [`PromptRef`](../sdk/llm_gateway_client/models.py#L36) | class | Prompt name and the exact version that was used. |
| [`GuardrailDecision`](../sdk/llm_gateway_client/models.py#L43) | class | One guardrail decision (no matched content is ever returned). |
| [`Message`](../sdk/llm_gateway_client/models.py#L52) | class | Assistant output message. |
| [`ChatResponse`](../sdk/llm_gateway_client/models.py#L59) | class | Response of POST /v1/chat. |
| [`ChatResponse.text()`](../sdk/llm_gateway_client/models.py#L80) | method | Shortcut for ``output.content``. |
| [`EmbeddingItem`](../sdk/llm_gateway_client/models.py#L85) | class | One embedding vector. |
| [`EmbeddingsResponse`](../sdk/llm_gateway_client/models.py#L92) | class | Response of POST /v1/embeddings. |
| [`StreamEvent`](../sdk/llm_gateway_client/models.py#L104) | class | A server-sent event from a streaming chat: ``meta``, ``delta``, ``done`` or ``error``. |
| [`StreamEvent.text()`](../sdk/llm_gateway_client/models.py#L111) | method | Text of a ``delta`` event (empty for other events). |
| [`FeedbackResponse`](../sdk/llm_gateway_client/models.py#L116) | class | Response of POST /v1/feedback. |

<!-- END:reference -->
