"""Generate infra/grafana/dashboards/llm-gateway.json from the panel list below.

Run: uv run python scripts/build_dashboard.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parents[1] / "infra" / "grafana" / "dashboards" / "llm-gateway.json"

# (title, [(promql, legend)], unit, width, x, y)
PANELS: list[tuple[str, list[tuple[str, str]], str, int, int, int]] = [
    ("Requests per second by status",
     [("sum by (status) (rate(gateway_requests_total[1m]))", "{{status}}")], "reqps", 12, 0, 0),
    ("Latency p50 / p95 / p99",
     [(f"histogram_quantile({q}, sum by (le) (rate(gateway_request_duration_seconds_bucket[5m])))",
       f"p{round(q * 100)}") for q in (0.5, 0.95, 0.99)], "s", 12, 12, 0),
    ("Estimated spend by team (USD/hour)",
     [("sum by (team) (rate(gateway_cost_usd_total[5m])) * 3600", "{{team}}")],
     "currencyUSD", 12, 0, 8),
    ("Tokens per second by team",
     [("sum by (team, direction) (rate(gateway_tokens_total[5m]))", "{{team}} {{direction}}")],
     "short", 12, 12, 8),
    ("Provider latency p95",
     [("histogram_quantile(0.95, sum by (le, provider) "
       "(rate(gateway_provider_duration_seconds_bucket[5m])))", "{{provider}}")], "s", 12, 0, 16),
    ("Provider errors",
     [("sum by (provider, kind) (rate(gateway_provider_errors_total[5m]))",
       "{{provider}} {{kind}}")], "short", 12, 12, 16),
    ("Circuit breaker state (0 closed, 1 half-open, 2 open)",
     [("gateway_circuit_breaker_state", "{{provider}}")], "short", 8, 0, 24),
    ("Fallbacks", [("sum by (alias) (rate(gateway_fallbacks_total[5m]))", "{{alias}}")],
     "short", 8, 8, 24),
    ("Cache results", [("sum by (result) (rate(gateway_cache_requests_total[5m]))", "{{result}}")],
     "short", 8, 16, 24),
    ("Guardrail decisions",
     [("sum by (stage, check, action) (rate(gateway_guardrail_events_total[5m]))",
       "{{stage}}/{{check}}/{{action}}")], "short", 12, 0, 32),
    ("Rate limited and errors by type",
     [("sum by (team, reason) (rate(gateway_rate_limited_total[5m]))", "429 {{team}} {{reason}}"),
      ("sum by (type) (rate(gateway_errors_total[5m]))", "error {{type}}")], "short", 12, 12, 32),
]  # fmt: skip


def build() -> dict[str, Any]:
    """Return the dashboard JSON model."""
    panels = []
    for i, (title, exprs, unit, w, x, y) in enumerate(PANELS, start=1):
        panels.append(
            {
                "id": i,
                "type": "timeseries",
                "title": title,
                "datasource": {"type": "prometheus", "uid": "prometheus"},
                "gridPos": {"h": 8, "w": w, "x": x, "y": y},
                "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
                "targets": [
                    {"refId": chr(65 + j), "expr": e, "legendFormat": legend}
                    for j, (e, legend) in enumerate(exprs)
                ],
            }
        )
    return {
        "uid": "llm-gateway",
        "title": "LLM Gateway",
        "schemaVersion": 39,
        "version": 1,
        "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"},
        "tags": ["llm-gateway"],
        "panels": panels,
        "templating": {"list": []},
        "annotations": {"list": []},
        "editable": True,
    }


def main() -> None:
    """Write the dashboard file."""
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(build(), indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
