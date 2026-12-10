# Changelog

All notable changes to `llm-gateway-client`. The package follows
[semantic versioning](https://semver.org/): breaking changes bump the major version.

## 0.1.0 - 2026-12-10

First release.

- `GatewayClient` (sync) and `AsyncGatewayClient` (async) with the same methods:
  `chat`, `chat_stream`, `embeddings`, `models`, `usage`, `feedback`.
- API key to short-lived JWT exchange (`/v1/auth/token`), refreshed 60 s before expiry and
  once more after a 401. `auth="api_key"` sends the key directly instead.
- Retries for 429 (except daily quota and spend cap), 502, 503, 504, connection errors and
  `409 idempotency-in-progress`. Exponential backoff with full jitter; `Retry-After` is
  honoured up to 30 s.
- Every non-streaming `chat` call sends an `Idempotency-Key` (generated if not given), so a
  retry never produces a second charge.
- Typed errors from problem+json bodies: `AuthenticationError`, `PermissionDeniedError`,
  `NotFoundError`, `InvalidRequestError`, `RateLimitError`, `UpstreamError`,
  `ConnectionFailedError`, all subclasses of `GatewayError`.
- Response models keep unknown fields, so newer gateway versions do not break this client.
