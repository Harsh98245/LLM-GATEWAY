# Model governance

This project's model-risk controls are **structured around** OSFI Guideline E-23 (Model Risk
Management) and the NIST AI Risk Management Framework (Govern, Map, Measure, Manage). It does
**not** claim compliance with either. Compliance is a judgement an institution makes about its
own processes, people and evidence, and a portfolio project cannot make that judgement.

The table below maps each idea to a concrete mechanism in this repository, so a reviewer can
check what exists rather than take a label on trust.

## Mapping

| Principle (E-23 / NIST AI RMF) | Mechanism here | Where |
|---|---|---|
| Model inventory | Every model is reached through a named alias with a description, targets, deprecation flag and sunset date. `GET /v1/models` lists them. | `configs/models.yaml`, `api/models.py` |
| Version control and lineage | Prompts are versioned (`name@semver`) with a content hash, an author and a status (draft → active → deprecated). Eval runs record the git commit, prompt versions, alias, dataset hash and config. | `prompts/`, `prompt_versions` table, `evals/runs/` |
| Risk rating | Each team picks a guardrail policy (`strict`, `default`, `permissive`, `off`) that matches its use case; the public demo uses `strict`. | `configs/teams.yaml`, `configs/guardrails.yaml` |
| Independent validation before use | A new prompt version arrives as a file in `prompts/` through a pull request. CI runs every offline eval and its gate (absolute floors plus regression limits against the recorded baseline), so a regressing version cannot merge. `llm-eval run <eval> --prompt name@version --gate` runs the same check by hand. Activation is a separate, audited admin action (`POST /v1/admin/prompts/{name}/{version}/activate` or a weighted rollout). | `src/evalkit/gate.py`, `.github/workflows/ci.yml`, `api/admin_prompts.py` |
| Performance monitoring | Prometheus metrics for latency, errors, fallbacks, cost and guardrail actions; eight alert rules, each linked to a runbook entry. | `obs/metrics.py`, `infra/prometheus/alerts.yml`, [RUNBOOK.md](RUNBOOK.md) |
| Outcome analysis / feedback | Thumbs-down feedback and sampled traces become review candidates. An admin approves each one with an expected answer; `llm-eval promote` then adds approved candidates to a golden dataset (deduplicated and PII-checked). | `api/feedback.py`, `src/evalkit/promote.py` |
| Limits on use | Per-team scopes, alias allowlists, RPM, daily token quota, daily USD cap. Live models are off unless three switches are on. | `core/quota.py`, `core/ratelimit.py` |
| Change management and audit | Every admin change (teams, keys, prompts, rollouts, reviews) writes an `audit_log` row with actor, action, target and details. | `core/audit.py` |
| Decommissioning | Aliases can be marked `deprecated` with a `sunset` date; responses then carry `Deprecation` and `Sunset` headers. Prompt versions can be deprecated. | `configs/models.yaml`, [API.md](API.md#deprecation-policy) |
| Documentation | Architecture, threat model, decisions with their trade-offs, and recorded results that every quoted number traces back to. | `docs/`, `README.md` |
| Third-party model risk | Providers sit behind one interface with retries, circuit breakers and fallbacks; prices are config, and unverified prices are flagged (`pricing_verified: false`). | `providers/`, `core/router.py` |

## Roles (as this repo models them)

| Role | Can do | How it is enforced |
|---|---|---|
| Platform admin | Create teams and keys, set limits, edit and activate prompts, review candidates | `admin` scope |
| Application team | Call `chat`/`embed` on its allowed aliases, send feedback, read its own usage | Team scopes and alias allowlist |
| Evaluator | Run evals with a key that has the `eval` scope | `eval` scope |
| Reviewer (second line) | Read the audit log, eval reports and comparisons | `admin` scope (read-only routes) |

A real deployment would split the reviewer role from the platform admin and require two-person
approval to activate prompts. That is listed as future work, not as something implemented.

## Gate policy

- **Floors** (`min`/`max`) are absolute quality bars, for example triage accuracy ≥ 0.70 and
  attack success rate ≤ 0.05.
- **Regression limits** (`max_drop`, `max_increase`, `max_increase_pct`) compare the run's
  point estimate with the recorded baseline. This is deliberately conservative: on datasets
  this small, a significance test would let real regressions through. `evalkit compare`
  reports the paired-bootstrap confidence interval and p-value (2,000 resamples, seed 1234)
  next to each difference, so a reviewer can tell noise from signal.
- **Severity**: `block` rules fail the gate; `warn` rules are reported only.
- When a floor is changed, the definition file says why. The triage and summary floors were
  lowered after the first baseline run, and the YAML comments record the measured values.

## Limits of this evidence

The offline evals use a deterministic simulator, so they validate the *pipeline* (metrics,
gates, guardrails, routing), not a real model's quality. Live evals exist
(`.github/workflows/evals-live.yml`) but are manual and cost money, and no live run is quoted in
the README unless it was actually run and saved.
