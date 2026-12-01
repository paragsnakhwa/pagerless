from __future__ import annotations

import fakeredis
import pytest

from pagerless_gateway.breaker import CircuitBreaker
from pagerless_gateway.limiter import Buckets, MemoryBuckets, RedisBuckets, TokenBucket


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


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


@pytest.fixture(params=["memory", "redis"])
def buckets(request: pytest.FixtureRequest) -> Buckets:
    if request.param == "memory":
        return MemoryBuckets(Clock())
    return RedisBuckets(fakeredis.FakeAsyncRedis())


# A near-zero refill rate, so wall-clock time between calls (the Redis store uses Redis's
# clock) cannot change the outcome.
RATE = 0.001


@pytest.mark.anyio
async def test_buckets_isolate_keys_and_refund(buckets: Buckets) -> None:
    assert await buckets.take("greedy", 1000, RATE, 1000) == 0
    assert await buckets.take("greedy", 1, RATE, 1000) > 0
    assert await buckets.take("polite", 500, RATE, 1000) == 0  # a different bucket
    await buckets.refund("greedy", 900, RATE, 1000)  # reserved 1000, used 100
    assert await buckets.take("greedy", 900, RATE, 1000) == 0
    assert await buckets.take("greedy", 1001, RATE, 1000) == float("inf")


@pytest.mark.anyio
async def test_redis_buckets_are_shared_between_replicas() -> None:
    server = fakeredis.FakeServer()
    a = RedisBuckets(fakeredis.FakeAsyncRedis(server=server))
    b = RedisBuckets(fakeredis.FakeAsyncRedis(server=server))
    assert await a.take("client:x", 800, RATE, 1000) == 0
    assert await b.take("client:x", 800, RATE, 1000) > 0  # replica b sees a's spend
    assert await b.take("client:x", 200, RATE, 1000) == 0


@pytest.mark.anyio
async def test_redis_bucket_refills_at_rate() -> None:
    buckets = RedisBuckets(fakeredis.FakeAsyncRedis())
    assert await buckets.take("k", 100, 1000.0, 100) == 0
    wait = await buckets.take("k", 100, 1000.0, 100)
    assert 0 < wait <= 0.1  # 100 tokens at 1000/s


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
