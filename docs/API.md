# API

The full machine-readable contract is [`openapi.json`](openapi.json), regenerated with
`make openapi` and checked in CI. Interactive docs are served at `/docs` when the gateway runs.
This page covers what OpenAPI does not say well: authentication, errors, headers, streaming
and the versioning policy.

## Authentication

Send `Authorization: Bearer <credential>`, where the credential is either:

- an **API key** (`lgw_<8 hex>_<secret>`), or
- a **JWT** from `POST /v1/auth/token`:

```bash
curl -s localhost:8000/v1/auth/token -H 'content-type: application/json' \
  -d '{"client_id": "lgw_1a2b3c4d", "client_secret": "<api key>", "scope": "chat"}'
# {"access_token": "...", "token_type": "bearer", "expires_in": 900, "scope": "chat"}
```

`client_id` is the key's prefix; `scope` is space-separated and optional (default: all of the
key's scopes). Tokens last 15 minutes and can only narrow the key's scopes.
Revoking the key invalidates its tokens immediately. The SDK handles the exchange and
refresh for you.

Scopes: `chat` (`/v1/chat`, `/v1/completions`, `/v1/feedback`), `embed` (`/v1/embeddings`),
`eval` (eval tooling), `admin` (`/v1/admin/*`). `/v1/models` and `/v1/usage` need any valid
credential and only show the caller's team.

## Endpoints

| Method and path | Purpose |
|---|---|
| `POST /v1/auth/token` | Exchange an API key for a JWT |
| `POST /v1/chat` | Chat completion with `messages` or a versioned `prompt` + `variables`; JSON or SSE |
| `POST /v1/embeddings` | Embeddings |
| `GET /v1/models` | Aliases your team may use (with deprecation info) |
| `GET /v1/usage?days=7` | Daily usage, cost and today's quota for your team |
| `POST /v1/feedback` | Thumbs up or down on a response, by `request_id` |
| `POST /v1/completions` | **Deprecated.** Legacy single-prompt completion; use `/v1/chat` |
| `/v1/admin/teams`, `/keys`, `/audit`, `/providers` | Teams, keys (create, rotate, revoke), audit log, provider status |
| `/v1/admin/prompts/...` | Prompt registry: drafts, activation, deprecation, rollouts, render preview |
| `/v1/admin/candidates/...` | Feedback-loop review queue and JSONL export |
| `GET /healthz`, `GET /readyz` | Liveness, and readiness (database and Redis) |
| `GET /metrics` | Prometheus metrics (bearer token when `GATEWAY_METRICS_TOKEN` is set) |

### Chat request

```json
{
  "prompt": "support-triage",
  "variables": {"ticket": "I was charged twice this month."},
  "max_tokens": 256,
  "cache": false,
  "user": "customer-123"
}
```

Either `messages` (up to 64) or `prompt` is required. `prompt` may pin a version
(`support-triage@1.1.0`); without one, the rollout weights choose, sticky per `user`.
`model` defaults to the prompt's model or `chat-default`. `response_format` with a JSON Schema
makes the gateway validate the output (a 502 `output-invalid` if the model breaks it).

### Chat response (abridged)

```json
{
  "id": "chat_…", "request_id": "req_…",
  "model": "chat-default", "provider": "fake-primary", "provider_model": "fake-large",
  "prompt": {"name": "support-triage", "version": "1.1.0"},
  "output": {"role": "assistant", "content": "{\"category\": \"billing\", …}"},
  "usage": {"input_tokens": 194, "output_tokens": 34},
  "cost": {"estimated_usd": 0.000728, "pricing_verified": false},
  "cache": {"status": "bypass"},
  "guardrails": [{"stage": "input", "check": "pii", "action": "redact", "detail": {"entities": {"email": 1}}}],
  "fallback_used": false, "attempts": 1, "latency_ms": 207.0, "warnings": []
}
```

`cost` is an estimate from `configs/models.yaml`; `pricing_verified: false` means the price
table has not been checked against the provider's current prices.

## Streaming

With `"stream": true` the response is `text/event-stream`:

```
event: delta
data: {"text": "Hello"}

event: done
data: { …the full chat response… }
```

An error after the stream has started arrives as `event: error` with a problem+json body.
When a policy can block the whole reply (an enforced JSON schema, a PII block or a system
prompt leak check), the gateway completes the call first and then streams it, so the first
token arrives later. See [ARCHITECTURE_EXPLAINED.md](ARCHITECTURE_EXPLAINED.md#life-of-a-chat-request).

## Headers

| Header | Direction | Meaning |
|---|---|---|
| `X-Request-ID` | both | Correlation id; sent back on every response and in every log line |
| `Idempotency-Key` | request | Non-streaming chat only. A retry with the same key returns the stored response; a different body is a 422; a still-running duplicate is a 409 |
| `X-RateLimit-Limit`, `X-RateLimit-Remaining` | response | Your team's per-minute bucket |
| `Retry-After` | response | On 429 and 503: seconds to wait |
| `Deprecation`, `Sunset`, `Link` | response | On deprecated endpoints and aliases (RFC 9745, RFC 8594) |
| `Cache-Control: no-store`, `X-Content-Type-Options: nosniff` | response | Always set on `/v1/*` |

## Errors

Every error is `application/problem+json` (RFC 9457):

```json
{"type": "urn:llm-gateway:problem:rate-limited", "title": "Rate limit exceeded",
 "status": 429, "detail": "60 requests per minute", "request_id": "req_…"}
```

| Status | `type` slug | When | Retry? |
|---|---|---|---|
| 400 | `input-blocked` | An input guardrail refused the request (e.g. prompt injection) | No |
| 400 | `prompt-variables-invalid`, `idempotency-key-invalid`, `idempotency-not-supported` | Bad request | No |
| 400 | `upstream-rejected-request` | The provider rejected the request as invalid (no fallback) | No |
| 401 | `unauthorized`, `invalid-client` | Missing, invalid, expired or revoked credential | No |
| 403 | `insufficient-scope`, `invalid-scope` | Valid credential without the needed scope | No |
| 403 | `model-not-allowed` | Alias not in your team's allowlist | No |
| 404 | `model-not-found`, `request-not-found`, `not-found` | Unknown alias, request id or admin object | No |
| 403 | `live-provider-disabled` | Alias needs a live provider that is not enabled for you | No |
| 409 | `idempotency-in-progress` | Same key still running | Yes, after a moment |
| 413 | `payload-too-large` | Body over 256 KiB | No |
| 422 | `output-blocked` | An output guardrail refused the reply | No |
| 422 | `validation-error`, `invalid-prompt-request` | The body failed validation | No |
| 422 | `idempotency-key-reused` | Same key, different body | No |
| 429 | `rate-limited` | Per-minute limit | Yes, after `Retry-After` |
| 429 | `token-quota-exceeded`, `spend-cap-reached` | Daily limit reached | Not until the next UTC day |
| 502 | `upstream-error`, `output-invalid` | All targets failed, or output broke the JSON schema | `upstream-error` yes |
| 503 | `upstream-unavailable`, `limits-unavailable`, `guardrail-unavailable`, `idempotency-unavailable` | A dependency is down; the gateway fails closed | Yes, after `Retry-After` |

The SDK maps these to typed exceptions and retries only the retryable ones.

## Versioning and deprecation policy

The API is versioned in the path (`/v1`). Within `v1`:

- **Additive changes** (new endpoints, new optional request fields, new response fields, new
  problem types) can ship at any time. Clients must ignore unknown fields; the SDK models
  keep them (`extra="allow"`).
- **Breaking changes** (removing or renaming fields or endpoints, changing types or
  semantics) only happen in a new major path (`/v2`), which then runs alongside `/v1`.

### Deprecation policy

When an endpoint or model alias is going away:

1. It is marked deprecated in the OpenAPI document and in `GET /v1/models` (for aliases).
2. Every response carries `Deprecation` (when it was deprecated), `Sunset` (when it will be
   removed) and a `Link` to the successor; chat responses also carry a warning.
3. The sunset date is at least **six months** after the announcement.
4. Usage of the deprecated item stays visible in metrics and request logs, so owners can see
   who still calls it before removal.

Current deprecations:

| Item | Deprecated | Sunset | Replacement |
|---|---|---|---|
| `POST /v1/completions` | 2026-12-01 | 2027-06-30 | `POST /v1/chat` |
| Alias `chat-legacy` | yes | 2027-06-30 | `chat-default` |

### SDK versioning

`llm-gateway-client` follows semantic versioning; see [`sdk/CHANGELOG.md`](../sdk/CHANGELOG.md).
