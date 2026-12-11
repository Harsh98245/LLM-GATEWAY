"""Run the load-test scenarios against a running gateway (``make up`` first) and save results.

    uv run python loadtests/run_scenarios.py [--base-url http://127.0.0.1:8000] [--quick]

Scenarios (all on fake providers):

1. overhead   provider latency set to 0 ms: measures the gateway's own cost per request
2. baseline   provider latency as configured (200 ms +/- 40 ms), 20 users
3. saturation same with 50 users: past single-worker capacity, to show queueing
4. cache      repeating requests with the cache on: hit rate and latency
5. ratelimit  traffic above the 60 rpm limit of ratelimit-demo: share of 429s
6. failover   the primary provider is taken down mid-run: errors, fallback share, recovery

Each scenario writes loadtests/results/<scenario>.json (committed) with the run settings,
machine notes and the numbers; raw locust CSVs go to loadtests/results/raw/ (ignored).
Fault injection must be enabled on the gateway (GATEWAY_ENABLE_FAULT_INJECTION=true).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from evalkit.target import http_keys  # noqa: E402

RESULTS = ROOT / "loadtests" / "results"
RAW = RESULTS / "raw"
LOCUSTFILE = ROOT / "loadtests" / "locustfile.py"


def admin(base: str, key: str, provider: str, **faults: Any) -> dict[str, Any]:
    """Set simulated faults on a fake provider through the admin API."""
    r = httpx.post(
        f"{base}/v1/admin/providers/{provider}/faults",
        json=faults,
        headers={"Authorization": f"Bearer {key}"},
        timeout=10,
    )
    r.raise_for_status()
    data: dict[str, Any] = r.json()
    return data


def providers(base: str, key: str) -> dict[str, dict[str, Any]]:
    """Current provider status keyed by name."""
    r = httpx.get(
        f"{base}/v1/admin/providers", headers={"Authorization": f"Bearer {key}"}, timeout=10
    )
    r.raise_for_status()
    return {p["name"]: p for p in r.json()}


def run_locust(
    name: str, user_class: str, users: int, spawn: int, seconds: int, base: str, env: dict[str, str]
) -> dict[str, Any]:
    """Run locust headless and return the aggregated stats row plus extra counters."""
    RAW.mkdir(parents=True, exist_ok=True)
    prefix = RAW / name
    extra_out = RAW / f"{name}_extra.json"
    locust = shutil.which("locust")
    if locust is None:
        raise SystemExit("locust not found; run `uv sync` first")
    cmd = [
        locust, "-f", str(LOCUSTFILE), user_class, "--headless", "-u", str(users),
        "-r", str(spawn), "-t", f"{seconds}s", "--host", base, "--csv", str(prefix),
        "--only-summary", "--loglevel", "WARNING",
    ]  # fmt: skip
    subprocess.run(  # noqa: S603 - fixed arguments
        cmd, env={**os.environ, **env, "LOCUST_EXTRA_OUT": str(extra_out)}, check=False
    )
    with (prefix.parent / f"{name}_stats.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    agg = next(r for r in rows if r["Name"] == "Aggregated")
    extra = json.loads(extra_out.read_text(encoding="utf-8")) if extra_out.exists() else {}
    requests = int(agg["Request Count"])
    return {
        "requests": requests,
        "failures": int(agg["Failure Count"]),
        "rps": float(agg["Requests/s"]),
        "latency_ms": {
            "p50": float(agg["50%"]),
            "p95": float(agg["95%"]),
            "p99": float(agg["99%"]),
            "avg": round(float(agg["Average Response Time"]), 1),
            "max": float(agg["Max Response Time"]),
        },
        "counters": extra,
        "users": users,
        "duration_s": seconds,
    }


def save(name: str, description: str, data: dict[str, Any]) -> None:
    """Write loadtests/results/<name>.json."""
    RESULTS.mkdir(parents=True, exist_ok=True)
    doc = {
        "scenario": name,
        "description": description,
        "recorded_at": datetime.now(UTC).isoformat(),
        "environment": {
            "target": "docker compose on the developer laptop (1 uvicorn worker, Postgres, Redis)",
            "providers": "fake (simulated latency; no real model calls)",
            "client_and_server_same_machine": True,
            "os": platform.platform(),
            "python": platform.python_version(),
        },
        **data,
    }
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"saved {path}")


def main() -> int:
    """Run all scenarios."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--quick", action="store_true", help="short runs for a smoke test")
    parser.add_argument("--only", default=None, help="comma-separated scenario names")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    keys = http_keys()
    missing = [t for t in ("loadtest", "ratelimit-demo", "platform-admin") if t not in keys]
    if missing:
        raise SystemExit(f"missing keys for {missing}: run `make setup` and `make up`")
    env = {
        "LOADTEST_KEY": keys["loadtest"],
        "RATELIMIT_KEY": keys["ratelimit-demo"],
        "LOADTEST_NONCE": datetime.now(UTC).strftime("%Y%m%d%H%M%S"),
    }
    akey = keys["platform-admin"]
    secs = 15 if args.quick else 60
    only = set(args.only.split(",")) if args.only else None
    original = providers(base, akey)
    lat = {n: p.get("latency_ms") for n, p in original.items() if p.get("latency_ms") is not None}

    def restore() -> None:
        for name, value in lat.items():
            admin(base, akey, name, down=False, error_rate=0.0, latency_ms=value)

    try:
        if not only or "overhead" in only:
            for name in lat:
                admin(base, akey, name, latency_ms=0)
            stats = run_locust("overhead", "ChatUser", 20, 20, secs, base, env)
            restore()
            save("overhead", "Provider latency set to 0 ms: gateway's own per-request cost "
                 "(auth, limits, guardrails, routing, usage logging).", stats)  # fmt: skip

        if not only or "baseline" in only:
            stats = run_locust("baseline", "ChatUser", 20, 20, secs, base, env)
            save("baseline", "Non-cached chat, 20 concurrent users, provider latency "
                 f"{lat.get('fake-primary')} ms (simulated).", stats)  # fmt: skip

        if not only or "saturation" in only:
            stats = run_locust("saturation", "ChatUser", 50, 25, secs, base, env)
            save("saturation", "Same as baseline with 50 users: more demand than one "
                 "uvicorn worker can serve, to show where queueing starts.", stats)  # fmt: skip

        if not only or "cache" in only:
            stats = run_locust("cache", "CachedUser", 20, 20, secs, base, env)
            c = stats["counters"]
            hits, misses = c.get("cache_hit", 0), c.get("cache_miss", 0)
            stats["cache_hit_rate"] = hits / (hits + misses) if hits + misses else None
            save("cache", "Cache-enabled chat over 20 repeating tickets, 20 users.", stats)

        if not only or "ratelimit" in only:
            stats = run_locust("ratelimit", "RateLimitUser", 5, 5, secs, base, env)
            c = stats["counters"]
            ok, limited = c.get("status_200", 0), c.get("status_429", 0)
            stats["accepted"] = ok
            stats["rejected_429"] = limited
            stats["share_429"] = limited / (ok + limited) if ok + limited else None
            stats["limit_rpm"] = 60
            # Token bucket: starts full (burst = 60) and refills 1 token/s, so at most
            # 60 + 60 * minutes requests can be accepted in the run.
            stats["max_allowed_by_bucket"] = 60 + 60 * secs / 60
            save("ratelimit", "5 users sending ~25 req/s to a team limited to 60 requests per "
                 "minute (token bucket, burst = 60).", stats)  # fmt: skip

        if not only or "failover" in only:
            timeline: list[dict[str, Any]] = []

            def chaos() -> None:
                time.sleep(secs / 4)
                admin(base, akey, "fake-primary", down=True)
                timeline.append({"t_s": secs / 4, "event": "fake-primary down"})
                time.sleep(secs / 2)
                admin(base, akey, "fake-primary", down=False)
                timeline.append({"t_s": 3 * secs / 4, "event": "fake-primary restored"})

            t = threading.Thread(target=chaos, daemon=True)
            t.start()
            stats = run_locust("failover", "ChatUser", 20, 20, secs, base, env)
            t.join()
            c = stats["counters"]
            served = {k[6:]: v for k, v in c.items() if k.startswith("model_")}
            total_ok = sum(served.values())
            stats["served_by"] = served
            stats["fallback_share"] = (
                served.get("fake-secondary/fake-large", 0) / total_ok if total_ok else None
            )
            stats["error_rate"] = (
                stats["failures"] / stats["requests"] if stats["requests"] else None
            )
            stats["timeline"] = timeline
            stats["breakers_after"] = {
                n: p["breaker_state"] for n, p in providers(base, akey).items()
            }
            save("failover", "fake-primary taken down for the middle half of the run; the "
                 "router falls back to fake-secondary.", stats)  # fmt: skip
    finally:
        restore()
    return 0


if __name__ == "__main__":
    sys.exit(main())
