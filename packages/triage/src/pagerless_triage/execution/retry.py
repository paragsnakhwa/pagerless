"""Retries with capped exponential backoff and full jitter.

Attempt ``n`` waits a random time in ``[0, min(cap, base * 2**(n-1))]``. The randomness
("full jitter") spreads retries out, so many workers that failed at once don't all hit the
target again at the same moment. Only errors marked retryable are retried; a 4xx that
means "your request is wrong" fails at once.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass


class StepError(Exception):
    retryable: bool = False


class RetryableError(StepError):
    """Worth another try: connection error, timeout, 5xx, 409 (key in flight), 429."""

    retryable = True


class PermanentError(StepError):
    """Trying again won't help: bad request, unknown target, verify deadline passed."""


class RetriesExhaustedError(StepError):
    def __init__(self, attempts: int, last: BaseException) -> None:
        super().__init__(f"gave up after {attempts} attempts: {last}")
        self.attempts = attempts
        self.last = last


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_s: float = 0.2
    cap_s: float = 5.0

    def delay(self, attempt: int, rng: random.Random) -> float:
        """Wait before attempt ``attempt + 1`` (attempts count from 1)."""
        return rng.uniform(0, min(self.cap_s, self.base_s * 2 ** (attempt - 1)))


async def with_retries[T](
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    rng: random.Random | None = None,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> T:
    rng = rng or random.Random()
    attempt = 1
    while True:
        try:
            return await fn()
        except StepError as e:
            if not e.retryable:
                raise
            if attempt >= policy.max_attempts:
                raise RetriesExhaustedError(attempt, e) from e
            wait = policy.delay(attempt, rng)
            if on_retry is not None:
                on_retry(attempt, e, wait)
            await asyncio.sleep(wait)
            attempt += 1
