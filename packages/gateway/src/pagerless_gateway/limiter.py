"""Token-bucket rate limiting, counted in tokens (LLM cost scales with tokens, not requests).

Each client has a bucket holding up to ``burst`` tokens that refills at
``tokens_per_minute / 60`` per second. A request reserves its worst case up front
(estimated prompt tokens + ``max_tokens``) and gets the unused part back once the real
usage is known. The same class limits requests per minute for a provider's free tier.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class TokenBucket:
    def __init__(
        self,
        rate_per_s: float,
        burst: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = rate_per_s
        self._burst = burst
        self._clock = clock
        self._level = burst
        self._last = clock()

    def _refill(self) -> None:
        now = self._clock()
        self._level = min(self._burst, self._level + (now - self._last) * self._rate)
        self._last = now

    def try_take(self, amount: float) -> float:
        """Take ``amount`` if available and return 0. Otherwise take nothing and return the
        seconds until it would be (``inf`` if it can never fit in the bucket)."""
        self._refill()
        if amount > self._burst:
            return float("inf")
        if self._level >= amount:
            self._level -= amount
            return 0.0
        return (amount - self._level) / self._rate if self._rate > 0 else float("inf")

    def refund(self, amount: float) -> None:
        self._level = min(self._burst, self._level + max(amount, 0.0))


class ClientLimiter:
    """One token bucket per client id, created on first use."""

    def __init__(
        self,
        tokens_per_minute: float,
        burst_tokens: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = tokens_per_minute / 60.0
        self._burst = burst_tokens
        self._clock = clock
        self._buckets: dict[str, TokenBucket] = {}

    def _bucket(self, client: str) -> TokenBucket:
        if client not in self._buckets:
            self._buckets[client] = TokenBucket(self._rate, self._burst, self._clock)
        return self._buckets[client]

    def reserve(self, client: str, tokens: int) -> float:
        """0 if reserved, else seconds the client should wait before retrying."""
        return self._bucket(client).try_take(tokens)

    def settle(self, client: str, reserved: int, actual: int) -> None:
        """Give back what a finished request reserved but did not use."""
        self._bucket(client).refund(reserved - actual)
