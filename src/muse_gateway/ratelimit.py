from __future__ import annotations

import time


class TokenBucket:
    """Per-key rate limit: `rate` requests per minute, bursts up to `burst`."""

    def __init__(self, rate_per_min: float, burst: int, clock=time.monotonic):
        self.default_rate = rate_per_min
        self.burst = max(1, burst)
        self.clock = clock
        self._state: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, rate_per_min: float | None = None) -> tuple[bool, float]:
        """(allowed, suggested seconds to wait)."""
        rate = (rate_per_min or self.default_rate) / 60.0
        now = self.clock()
        tokens, last = self._state.get(key, (float(self.burst), now))
        tokens = min(float(self.burst), tokens + (now - last) * rate)
        if tokens >= 1.0:
            self._state[key] = (tokens - 1.0, now)
            return True, 0.0
        self._state[key] = (tokens, now)
        return False, (1.0 - tokens) / rate if rate > 0 else 60.0
