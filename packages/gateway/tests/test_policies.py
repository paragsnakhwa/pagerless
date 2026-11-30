from __future__ import annotations

import pytest

from pagerless_gateway.breaker import CircuitBreaker
from pagerless_gateway.limiter import ClientLimiter, TokenBucket


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_token_bucket_refills_and_reports_wait() -> None:
    clock = Clock()
    b = TokenBucket(rate_per_s=10, burst=100, clock=clock)
    assert b.try_take(100) == 0
    assert b.try_take(50) == pytest.approx(5.0)  # needs 5 s at 10/s
    clock.t = 5
    assert b.try_take(50) == 0


def test_token_bucket_request_larger_than_burst_never_fits() -> None:
    assert TokenBucket(10, 100).try_take(101) == float("inf")


def test_refund_is_capped_at_burst() -> None:
    b = TokenBucket(1, 10, clock=Clock())
    b.refund(1000)
    assert b.try_take(10) == 0
    assert b.try_take(1) > 0


def test_limiter_isolates_clients_and_settles_unused_tokens() -> None:
    clock = Clock()
    lim = ClientLimiter(tokens_per_minute=600, burst_tokens=1000, clock=clock)
    assert lim.reserve("greedy", 1000) == 0
    assert lim.reserve("greedy", 1) > 0
    assert lim.reserve("polite", 500) == 0  # a different bucket
    lim.settle("greedy", reserved=1000, actual=100)  # 900 given back
    assert lim.reserve("greedy", 900) == 0


def test_breaker_opens_then_probes_then_closes() -> None:
    clock = Clock()
    b = CircuitBreaker(failure_threshold=2, cooldown_s=10, clock=clock)
    b.record_failure()
    assert b.allow()
    b.record_failure()
    assert b.state == "open" and not b.allow()
    clock.t = 10
    assert b.state == "half-open"
    assert b.allow() and not b.allow()  # only one probe at a time
    b.record_success()
    assert b.state == "closed" and b.allow()


def test_failed_probe_reopens() -> None:
    clock = Clock()
    b = CircuitBreaker(failure_threshold=1, cooldown_s=10, clock=clock)
    b.record_failure()
    clock.t = 10
    assert b.allow()
    b.record_failure()
    assert b.state == "open"
    clock.t = 19
    assert b.state == "open"


def test_success_resets_consecutive_failures() -> None:
    b = CircuitBreaker(failure_threshold=2)
    b.record_failure()
    b.record_success()
    b.record_failure()
    assert b.state == "closed"
