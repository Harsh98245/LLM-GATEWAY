"""Locust users for the gateway load tests. Fake providers only; never point this at live
providers. Each scenario selects one user class with ``--class-picker``-free tags:

* ``ChatUser``      non-cached chat on chat-default (team loadtest)
* ``CachedUser``    cache-enabled chat over 20 repeating tickets (team loadtest)
* ``RateLimitUser`` hammering the 60 rpm ratelimit-demo team

Keys come from env vars set by run_scenarios.py (read from .env, never printed). Per-request
details the CSV stats cannot hold (which provider served it, cache status) are counted
here and written to LOCUST_EXTRA_OUT when the test stops.
"""

from __future__ import annotations

import json
import os
import random
import threading
from collections import Counter

from locust import HttpUser, between, constant, events, task

EXTRA = Counter()
_LOCK = threading.Lock()

TICKETS = [
    "My card was declined at the store even though I have funds.",
    "I was charged twice for the same order on Monday.",
    "I'm locked out of online banking after too many attempts.",
    "What is the rate for a five-year fixed mortgage?",
    "Someone used my card at a store I have never visited.",
    "My replacement card has not arrived yet.",
    "How do I order cheques?",
    "The refund for my cancelled flight never arrived.",
    "Two-factor codes go to my old phone number.",
    "Can I pay off my car loan early?",
    "Tap to pay stopped working on my debit card.",
    "There are transfers I did not make from my savings.",
    "Is the branch open on Saturday?",
    "The hotel hold on my card was never released.",
    "I forgot my card PIN.",
    "Can I increase my line of credit?",
    "My gym keeps charging me after I cancelled.",
    "How do I update my mailing address?",
    "The ATM kept my card.",
    "I got a text asking for my PIN and I replied.",
]


def _count(response: object) -> None:
    headers = getattr(response, "headers", {}) or {}
    status = getattr(response, "status_code", 0)
    with _LOCK:
        EXTRA[f"status_{status}"] += 1
        if status == 200:
            EXTRA[f"model_{headers.get('x-model-used', 'unknown')}"] += 1
            EXTRA[f"cache_{headers.get('x-cache', 'unknown')}"] += 1


@events.quitting.add_listener
def _dump(environment: object, **_: object) -> None:
    out = os.environ.get("LOCUST_EXTRA_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(dict(EXTRA), f, indent=2)


class _GatewayUser(HttpUser):
    abstract = True
    key_env = "LOADTEST_KEY"

    def on_start(self) -> None:
        self.client.headers["Authorization"] = f"Bearer {os.environ[self.key_env]}"

    def _chat(self, body: dict[str, object], name: str) -> None:
        with self.client.post("/v1/chat", json=body, name=name, catch_response=True) as r:
            _count(r)
            if r.status_code == 429 and self.key_env == "RATELIMIT_KEY":
                r.success()  # expected in the rate-limit scenario; counted separately
            elif r.status_code != 200:
                r.failure(f"HTTP {r.status_code}")


class ChatUser(_GatewayUser):
    """Steady non-cached chat traffic."""

    wait_time = between(0.05, 0.15)

    @task
    def chat(self) -> None:
        ticket = random.choice(TICKETS) + f" (ref {random.randint(0, 10**9)})"
        self._chat(
            {"prompt": "support-triage", "variables": {"ticket": ticket}, "max_tokens": 200},
            "chat",
        )


class CachedUser(_GatewayUser):
    """Repeating requests with the exact-match cache turned on.

    LOADTEST_NONCE (set per run) makes the 20 tickets new for every run, so each run starts
    with a cold cache: the first request per ticket is a miss, the rest are hits.
    """

    wait_time = between(0.05, 0.15)

    @task
    def chat(self) -> None:
        ticket = random.choice(TICKETS) + f" [{os.environ.get('LOADTEST_NONCE', '')}]"
        self._chat(
            {"prompt": "support-triage", "variables": {"ticket": ticket}, "cache": True,
             "max_tokens": 200},
            "chat_cached",
        )  # fmt: skip


class RateLimitUser(_GatewayUser):
    """More traffic than the 60 rpm limit allows."""

    key_env = "RATELIMIT_KEY"
    wait_time = constant(0.2)

    @task
    def chat(self) -> None:
        self._chat(
            {"messages": [{"role": "user", "content": "Hello"}], "max_tokens": 50},
            "chat_ratelimited",
        )
