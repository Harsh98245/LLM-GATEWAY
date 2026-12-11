# Runbook

Each Prometheus alert in `infra/prometheus/alerts.yml` links to one section below. Every
section follows the same order: what it means, how to confirm it, how to mitigate it, and how
to close it out.

Useful handles:

- Dashboards: Grafana at http://127.0.0.1:3000 (dashboard "LLM Gateway"). Traces: Jaeger at
  http://127.0.0.1:16686. Metrics: Prometheus at http://127.0.0.1:9090.
- Logs: `docker compose logs -f gateway` locally; CloudWatch log group `/ecs/llm-gateway-<env>`
  in AWS. Every log line is JSON with `request_id`, `team`, `alias`, `status`.
- Admin API: `GET /v1/admin/providers` (circuit state per target), `GET /v1/admin/audit`.
- Every response carries `X-Request-ID`, so search logs and Jaeger by that id.

---

## high-error-rate

**Alert:** `GatewayHighErrorRate`, more than 5% of requests end with `status="error"` for 5 minutes.

1. **Confirm.** Grafana panel "Rate limited and errors by type", or
   `sum by (type) (rate(gateway_errors_total[5m]))`. Find the dominant `type`.
2. **Triage by type.**
   - `provider_*`, `upstream-error`, `upstream-unavailable` → see [provider-outage](#provider-outage).
   - `limits_unavailable` → see [redis-down](#redis-down).
   - `guardrail-unavailable` → see [guardrail-errors](#guardrail-errors).
   - `output-invalid` (502) → a prompt now produces invalid JSON. Check recent prompt
     activations in `GET /v1/admin/audit`, then roll back with
     `PUT /v1/admin/prompts/{name}/rollout` or activate the previous version.
   - 500 with no type → a bug. Pick a `request_id` from the logs, open its trace, and roll
     back the last deploy (`deploy.yml`, previous image tag).
3. **Close out.** Note the cause, the time window and the affected teams; add a regression test.

## high-latency

**Alert:** `GatewayHighLatencyP95`, p95 above 3 seconds for 10 minutes.

1. **Confirm.** Compare `gateway_request_duration_seconds` (end to end) with
   `gateway_provider_duration_seconds` (Grafana "Provider latency p95"). If the provider share dominates, the provider is slow; see
   [provider-outage](#provider-outage).
2. **If the gateway overhead grew:** check CPU and memory of the task, and the number of
   in-flight requests. The measured single-worker ceiling is in
   `loadtests/results/saturation.json`; scale out the ECS service (`desired_count`) rather
   than raising concurrency inside one worker.
3. **If streams buffer:** teams on policies that block on output (strict, or JSON schema
   requests) get buffered streams, so their time-to-first-token equals the total time. That
   is expected; move the team to a redact-only policy if latency matters more.

## provider-outage

**Alerts:** `ProviderCircuitOpen` (a breaker is open) and `FallbackRateHigh` (more than 20% of
requests use a fallback).

1. **Confirm.** `GET /v1/admin/providers` shows the breaker state per target. Check the
   provider's public status page.
2. **Mitigate.** Fallbacks are automatic and ordered by alias. If the fallback target is more
   expensive, watch [spend-spike](#spend-spike). To take a target out entirely, remove it from
   the alias in `configs/models.yaml` and redeploy.
3. **Recover.** Breakers half-open after their cool-down and close on success; no action
   needed. Confirm `gateway_fallbacks_total` returns to its baseline.
4. **Practice.** `loadtests/run_scenarios.py failover` takes the primary fake provider down
   mid-run through `POST /v1/admin/providers/{name}/faults` (dev only, needs
   `GATEWAY_ENABLE_FAULT_INJECTION=true`).

## spend-spike

**Alert:** `TeamSpendNearCap`, a team spent more than $2 in the last hour.

1. **Confirm.** `GET /v1/usage?team=<name>` (admin) or the Grafana panel "Estimated spend by
   team (USD/hour)".
   Group by alias and key prefix in the logs to find the source.
2. **Mitigate.** The daily cap stops spend automatically (429 `spend-cap-reached`). To stop it
   sooner: lower the team's `spend_per_day_usd` with `PATCH /v1/admin/teams/{id}`, or revoke the
   key (`POST /v1/admin/keys/{id}/revoke`) if it looks leaked.
3. **If a key leaked:** revoke it, issue a new one with `rotate`, check `audit_log` for admin
   actions taken with it, and follow [SECURITY.md](SECURITY.md).

## guardrail-spike

**Alert:** `GuardrailBlockSpike`, more than one block per second for 10 minutes.

1. **Confirm.** `gateway_guardrail_events_total` by `check` and `action`, then the
   `guardrail_events` table by `team_id`. Rows hold the check name and a short detail, never
   the raw text.
2. **Decide.**
   - Many `injection` blocks from one key → probably an attack. Lower that team's RPM or
     revoke the key.
   - Blocks across many teams after a deploy or config change → probably a false-positive
     regression. Run `make evals` (the `safety-injection` false-positive rate) and roll back
     `configs/guardrails.yaml` if it rose.
3. **Close out.** Add the confirmed false positives to `datasets/injection/` as benign cases.

## guardrail-errors

**Alert:** `GuardrailErrors`, guardrail checks are crashing.

1. **Meaning.** On `fail_mode: closed` policies, users get 503 `guardrail-unavailable`. On
   `open` policies, requests continue unchecked and an `error_allow` event is logged.
2. **Confirm.** Search the logs for `guardrail` exceptions. The usual cause is the optional
   classifier (its alias is down) or Presidio failing to load.
3. **Mitigate.** Set `classifier_enabled: false` or `use_presidio: false` for the policy and
   redeploy. The regex and heuristic checks have no external dependencies.

## redis-down

**Alert:** `LimitsUnavailable`, rate limits and quotas cannot be checked.

1. **Meaning.** The gateway fails closed: every chat and embedding request returns 503
   `limits-unavailable`. Cache and idempotency also degrade (cache misses; idempotency keys
   cannot be claimed).
2. **Confirm.** `GET /readyz` returns `"redis": false`. Locally: `docker compose ps redis`. In
   AWS: the ElastiCache console and its events.
3. **Mitigate.** Restart or fail over Redis. Do **not** switch limits to fail open: that would
   remove the spend cap, which is the cost-safety guarantee.
4. **After recovery.** Counters for the current day are lost if Redis lost its data, so teams
   get a fresh allowance. Check `request_logs` for the day's real spend if the cap matters.

---

## Routine operations

| Task | How |
|---|---|
| Create a team or key | `POST /v1/admin/teams`, `POST /v1/admin/teams/{id}/keys` (the key is shown once) |
| Rotate a key | `POST /v1/admin/keys/{id}/rotate` with `grace_hours`. The old key expires after the grace period; revoke it to end it at once. |
| Ship a prompt change | Add `prompts/<name>/<version>.yaml` in a PR (CI runs the eval gate) → after merge, canary it with `PUT /v1/admin/prompts/{name}/rollout` → activate with `POST .../{version}/activate` |
| Review feedback candidates | `GET /v1/admin/candidates` → `POST .../review` with `expected` → `GET .../export` → `llm-eval promote --dest datasets/<eval>.jsonl` |
| Apply DB migrations | The container runs `alembic upgrade head` at start. To run it by hand: `uv run alembic upgrade head`. |
| Tear down AWS | `make destroy` (asks for confirmation, then runs `terraform destroy` for the chosen tier) |
