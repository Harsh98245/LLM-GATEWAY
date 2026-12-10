"""Per-provider circuit breaker (closed -> open -> half-open -> closed)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

State = Literal["closed", "open", "half_open"]
STATE_VALUE = {"closed": 0, "half_open": 1, "open": 2}


class CircuitBreaker:
    """Stops calls to a provider after repeated failures, then probes it again.

    * closed: calls pass; ``failure_threshold`` consecutive failures open the circuit
    * open: calls are refused until ``recovery_s`` seconds pass
    * half_open: one trial call is allowed; success closes, failure re-opens

    State is per process (each gateway worker keeps its own breaker).
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        recovery_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        on_change: Callable[[str, State], None] | None = None,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_s = recovery_s
        self._clock = clock
        self._on_change = on_change
        self._state: State = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False

    def _set(self, state: State) -> None:
        if state != self._state:
            self._state = state
            if self._on_change:
                self._on_change(self.name, state)

    @property
    def state(self) -> State:
        """Current state, moving open -> half_open once the recovery time has passed."""
        if self._state == "open" and self._clock() - self._opened_at >= self.recovery_s:
            self._set("half_open")
            self._trial_in_flight = False
        return self._state

    def allow(self) -> bool:
        """True if a call may go to the provider now."""
        state = self.state
        if state == "closed":
            return True
        if state == "half_open" and not self._trial_in_flight:
            self._trial_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        """A call succeeded: reset failures and close the circuit."""
        self._failures = 0
        self._trial_in_flight = False
        self._set("closed")

    def record_failure(self) -> None:
        """A call failed: count it, and open the circuit if the threshold is reached."""
        self._trial_in_flight = False
        if self._state == "half_open":
            self._open()
            return
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._open()

    def _open(self) -> None:
        self._opened_at = self._clock()
        self._failures = 0
        self._set("open")


class BreakerBoard:
    """One breaker per provider name, created on first use."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_s: float = 10.0,
        on_change: Callable[[str, State], None] | None = None,
    ) -> None:
        self._breakers: dict[str, CircuitBreaker] = {}
        self.failure_threshold = failure_threshold
        self.recovery_s = recovery_s
        self.on_change = on_change

    def get(self, provider: str) -> CircuitBreaker:
        """Return the breaker for a provider."""
        if provider not in self._breakers:
            self._breakers[provider] = CircuitBreaker(
                provider, self.failure_threshold, self.recovery_s, on_change=self.on_change
            )
        return self._breakers[provider]

    def states(self) -> dict[str, State]:
        """Snapshot of every breaker's state."""
        return {name: b.state for name, b in self._breakers.items()}
