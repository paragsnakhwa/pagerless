"""Token-bucket rate limiting, counted in tokens (LLM cost scales with tokens, not requests).

Each client has a bucket holding up to ``burst`` tokens that refills at
``tokens_per_minute / 60`` per second. A request reserves its worst case up front
(estimated prompt tokens + ``max_tokens``) and gets the unused part back once the real
usage is known. The same buckets limit requests per minute for a provider's plan.

Two stores hold the buckets:
- ``MemoryBuckets``: in the process; fine for one Gateway replica.
- ``RedisBuckets``: in Redis, updated by one Lua script so the read-refill-take step is atomic
  and every replica shares one bucket per client (and per provider quota). Redis's own clock
  (``TIME``) is used, so replicas with skewed clocks still agree.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from redis.asyncio import Redis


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


class Buckets(Protocol):
    """Named token buckets. ``rate_per_s`` and ``burst`` are passed on every call, so a
    bucket is created on first use and config changes apply without a migration."""

    async def take(self, key: str, amount: float, rate_per_s: float, burst: float) -> float:
        """0 if taken, else seconds until ``amount`` would fit (``inf``: never)."""
        ...

    async def refund(self, key: str, amount: float, rate_per_s: float, burst: float) -> None: ...


class MemoryBuckets:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._buckets: dict[str, TokenBucket] = {}

    def _bucket(self, key: str, rate_per_s: float, burst: float) -> TokenBucket:
        if key not in self._buckets:
            self._buckets[key] = TokenBucket(rate_per_s, burst, self._clock)
        return self._buckets[key]

    async def take(self, key: str, amount: float, rate_per_s: float, burst: float) -> float:
        return self._bucket(key, rate_per_s, burst).try_take(amount)

    async def refund(self, key: str, amount: float, rate_per_s: float, burst: float) -> None:
        self._bucket(key, rate_per_s, burst).refund(amount)


# KEYS[1]: bucket hash. ARGV: amount (negative = refund), rate per s, burst.
# Returns the wait in seconds as a string (Lua numbers become integers in replies), -1 = never.
_BUCKET_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local amount, rate, burst = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local v = redis.call('HMGET', KEYS[1], 'level', 'ts')
local level = tonumber(v[1]) or burst
local ts = tonumber(v[2]) or now
level = math.min(burst, level + math.max(0, now - ts) * rate)
local wait = 0
if amount < 0 then
  level = math.min(burst, level - amount)
elseif amount > burst then
  wait = -1
elseif level >= amount then
  level = level - amount
elseif rate > 0 then
  wait = (amount - level) / rate
else
  wait = -1
end
redis.call('HSET', KEYS[1], 'level', tostring(level), 'ts', tostring(now))
local full_in = 60
if rate > 0 then full_in = math.ceil(burst / rate) + 1 end
redis.call('EXPIRE', KEYS[1], full_in)
return tostring(wait)
"""


class RedisBuckets:
    """Buckets shared by every Gateway replica. A bucket expires once it would be full again,
    so idle clients cost no memory."""

    def __init__(self, redis: Redis, prefix: str = "pgw:bucket:") -> None:
        self._redis = redis
        self._prefix = prefix
        self._script = redis.register_script(_BUCKET_LUA)

    async def _run(self, key: str, amount: float, rate_per_s: float, burst: float) -> float:
        out = await self._script(keys=[self._prefix + key], args=[amount, rate_per_s, burst])
        wait = float(out)
        return float("inf") if wait < 0 else wait

    async def take(self, key: str, amount: float, rate_per_s: float, burst: float) -> float:
        return await self._run(key, amount, rate_per_s, burst)

    async def refund(self, key: str, amount: float, rate_per_s: float, burst: float) -> None:
        if amount > 0:
            await self._run(key, -amount, rate_per_s, burst)
