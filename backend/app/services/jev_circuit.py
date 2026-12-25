from __future__ import annotations

import threading
import time


class JevCircuitBreaker:
    """In-process circuit breaker for Jev availability routing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._probe_in_flight = False

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
            self._probe_in_flight = False

    def should_attempt(
        self,
        *,
        key_configured: bool,
        cooldown_seconds: float,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        if not key_configured:
            return False, "missing_api_key"
        current = time.monotonic() if now is None else now
        with self._lock:
            if current < self._open_until:
                return False, "circuit_open"
            if self._open_until and self._probe_in_flight:
                return False, "circuit_open"
            if self._open_until:
                # Half-open: only one request probes Jev after cooldown.
                self._probe_in_flight = True
            return True, None

    def record_result(
        self,
        *,
        success: bool,
        failure_threshold: int,
        cooldown_seconds: float,
        now: float | None = None,
    ) -> None:
        current = time.monotonic() if now is None else now
        threshold = max(1, int(failure_threshold))
        cooldown = max(0.0, float(cooldown_seconds))
        with self._lock:
            if success:
                self._failures = 0
                self._open_until = 0.0
                self._probe_in_flight = False
                return
            self._failures += 1
            if self._probe_in_flight or self._failures >= threshold:
                self._open_until = current + cooldown
            self._probe_in_flight = False


JEV_CIRCUIT = JevCircuitBreaker()
