"""Adaptive token-bucket rate limiter for async HTTP requests."""

from __future__ import annotations

import asyncio
import time

from .config import (
    INITIAL_RATE, MAX_RATE, MIN_RATE,
    RATE_INCREASE_FACTOR, RATE_DECREASE_FACTOR, RATE_STABLE_WINDOW_S,
)


class RateLimiter:
    """Async token-bucket rate limiter with adaptive rate adjustment."""

    def __init__(self, rate_per_min: float = INITIAL_RATE) -> None:
        self._rate_per_min = rate_per_min
        self._interval = 60.0 / rate_per_min
        self._tokens = 1.0
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()
        self._last_error_time = 0.0
        self._last_adjust_time = time.monotonic()

    @property
    def rate_per_min(self) -> float:
        return self._rate_per_min

    async def acquire(self) -> None:
        """Wait until a token is available, then consume it."""
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(1.0, self._tokens + elapsed / self._interval)
            self._last_refill = now

            if self._tokens < 1.0:
                wait = (1.0 - self._tokens) * self._interval
                await asyncio.sleep(wait)
                self._tokens = 0.0
                self._last_refill = time.monotonic()
            else:
                self._tokens -= 1.0

    def on_error(self) -> None:
        """Called on 429/503 — halve the rate."""
        self._last_error_time = time.monotonic()
        new_rate = max(MIN_RATE, self._rate_per_min * RATE_DECREASE_FACTOR)
        if new_rate != self._rate_per_min:
            self._rate_per_min = new_rate
            self._interval = 60.0 / new_rate

    def maybe_increase(self) -> None:
        """Called after a successful request — increase rate if stable."""
        now = time.monotonic()
        if (
            now - self._last_error_time > RATE_STABLE_WINDOW_S
            and now - self._last_adjust_time > RATE_STABLE_WINDOW_S
            and self._rate_per_min < MAX_RATE
        ):
            self._rate_per_min = min(MAX_RATE, self._rate_per_min * RATE_INCREASE_FACTOR)
            self._interval = 60.0 / self._rate_per_min
            self._last_adjust_time = now
