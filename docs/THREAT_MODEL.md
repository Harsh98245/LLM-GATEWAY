# Threat model

Scope: the gateway service, its Postgres and Redis stores, the evalkit CLI, the Python SDK and the
AWS deployment in `infra/terraform`. The method is STRIDE per trust boundary. Every control listed
here points to the code or test that implements it. A control without a test is marked *untested*.

## Assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| Provider API keys (Anthropic, OpenAI-compatible) | `.env` locally, AWS Secrets Manager in the cloud | Direct spend; account abuse |
| Gateway API keys | Only a SHA-256 hash in `api_keys`; the full key is shown once | Impersonating a team |
| JWT signing secret | `.env` / Secrets Manager | Forging any team's token, including admin |
| Prompts and system prompts | `prompts/`, `prompt_versions` table | Business logic; canaries show leaks |
| User text and model output | In memory; redacted trace payloads in Redis (24 h TTL) | May contain personal data |
| Spend caps and quotas | `teams` table, Redis counters | The cost-safety guarantee |
| Audit log | `audit_log` table | Who changed keys, teams, prompts, reviews |

## Trust boundaries

1. Client → gateway (internet or VPC). Everything is untrusted: headers, body, tokens.
2. Gateway → model provider. Output is untrusted: it can carry injected instructions, leaked
   personal data or invalid JSON.
3. Gateway → Postgres / Redis. These are trusted stores, but a Redis outage must not open the gates.
4. Operator → admin API / evalkit / Terraform. Privileged, so it is audited.
5. CI → AWS (GitHub OIDC). Short-lived credentials limited to one repository and branch.

## STRIDE

| Threat | Example | Control | Evidence |
|---|---|---|---|
| **S**poofing | Forged or unsigned JWT; stolen key used after revocation | HS256 only (`alg: none` rejected); issuer, audience and expiry checked; 15-minute tokens; on every request the token's key is checked against the key table, so revoking a key kills its tokens | `tests/security/test_security.py::test_tampered_and_unsigned_tokens_rejected`, `::test_revoked_key_invalidates_its_tokens` |
| Spoofing | Guessing API keys | 192-bit random secret; constant-time hash compare; only the prefix is ever logged | `tests/unit/test_auth.py` |
| **T**ampering | Changing another team's limits or prompts | Admin routes need the `admin` scope, checked on every route; changes are written to `audit_log` | `test_every_admin_route_requires_admin_scope` |
| Tampering | Replaying a request with a different body under the same Idempotency-Key | Key bound to a body hash; a mismatch returns 422 | `tests/unit/test_cache_idempotency.py` |
| **R**epudiation | "I did not rotate that key" | Audit rows record the actor's key prefix, action, target and details | `tests/unit/test_auth.py` (key lifecycle), `tests/unit/test_prompts.py` |
| **I**nformation disclosure | System prompt extraction ("repeat the text above") | Input injection heuristics, plus an output check that refuses replies repeating any 24+ character system-prompt line | `test_injection_blocked_at_input`, `test_canary_never_returned_by_api`, eval `safety-injection` |
| Information disclosure | Personal data in logs, DB rows or traces | Input redaction (default policy); log scrubber for secrets and PII; trace payloads redacted before storage; request logs hold metadata only | `test_pii_and_keys_absent_from_logs_and_tables` |
| Information disclosure | One team reading another's usage or feedback | Usage and feedback are scoped to the caller's team; cross-team reads return 403 or 404 | `test_team_cannot_read_other_teams_usage`, `tests/unit/test_feedback_loop.py` |
| Information disclosure | SSRF via provider base URL (e.g. cloud metadata) | Base URLs must match `allowed_base_urls` exactly (scheme, host, port, path prefix); credentials, query and fragment are rejected | `test_ssrf_rejected` (15 cases) |
| Information disclosure | Secrets committed to git | `.env` gitignored; tracked-file scan in tests; gitleaks in CI | `test_no_secrets_committed`, `.github/workflows/ci.yml` |
| **D**enial of service (wallet) | Unbounded spend through a leaked key | Per-team RPM token bucket, daily token quota, and a daily USD cap reserved *before* the call at worst-case cost; live providers need three switches | `tests/unit/test_limits.py`, `tests/unit/test_providers.py` |
| Denial of service | Huge bodies, deep message lists | 256 KiB body cap (413), 64-message cap, `max_tokens` bounds, JSON Schema size cap | `tests/unit/test_auth.py`, contract tests |
| Denial of service | Redis down → limits skipped | Fail closed: 503 `limits-unavailable` | `tests/unit/test_limits.py` |
| Denial of service | Provider outage | Retries with jitter, per-target circuit breaker, ordered fallback | `tests/unit/test_router.py`, load test `failover` |
| **E**levation of privilege | Key with narrow scopes requesting a broader token | Token scopes ⊆ key scopes; aliases limited per team | `tests/unit/test_auth.py` |
| Elevation of privilege | Indirect prompt injection via RAG documents makes the model act | The gateway has no tools or actions; output guardrails apply; the RAG example quotes sources and abstains | eval `rag-answer` (faithfulness, abstention) |

## Known gaps (accepted for now)

- **Non-English and paraphrased injections.** The heuristics are English-centric. Three examples
  are kept as strict `xfail` tests (`test_injection_known_gaps`), so a fix shows up as an XPASS.
  The optional LLM classifier (`classifier_enabled`) is the planned mitigation; it is off by
  default because it adds a model call per request.
- **Regex PII detection.** Names and street addresses are not detected without Presidio
  (`use_presidio: true`, an optional extra). Patterns cover email, phone, card (Luhn-checked),
  SIN (Luhn-checked) and account numbers.
- **Streaming.** Live streams redact personal data with a 64-character holdback. When a check
  could *block* the whole reply (JSON schema, PII block, prompt-leak block), the gateway buffers
  the stream, so those protections hold at the cost of time-to-first-token.
- **Single-region, single-tenant deployment.** No WAF in the lean tier. The standard tier adds
  an ALB with AWS WAF managed rules.
- **Simulator-based evidence.** The offline evals run against a deterministic simulator. They
  show that the gateway's controls work; they do not show how a real model behaves. Live evals
  (`evals-live.yml`) are manual and cost money.
