"""A fake model backend for tests and load tests: no network, no quota, deterministic.

Latency, output length, price and failures are settable, so the load test can show what the
Gateway does (cache, routing, fallback, limits) without spending free-tier requests. Numbers
measured against it describe the Gateway, not a real model; the README says so.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from pagerless_core import ChatMessage, Completion
from pagerless_gateway.config import BackendSpec
from pagerless_gateway.errors import BackendError
from pagerless_gateway.tokens import estimate_tokens


@dataclass
class StubBackend:
    spec: BackendSpec
    latency_s: float = 0.2
    jitter_s: float = 0.0
    output_tokens: int = 120
    fail: bool = False
    """When true every call raises a retryable error, as a dead provider would."""
    fail_after_s: float = 0.0
    """How long a failing call takes to fail (a timeout-like failure is slow)."""
    token_delay_s: float = 0.0
    """Streaming only: ``latency_s`` is time to the first word, then this per further word."""
    fail_mid_stream: bool = False
    concurrency: int | None = None
    """Simultaneous calls it can serve, like a GPU's batch slots; extra calls queue."""
    seed: int = 0
    calls: int = field(default=0, init=False)
    _rng: random.Random = field(init=False)
    _slots: asyncio.Semaphore | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)
        if self.concurrency:
            self._slots = asyncio.Semaphore(self.concurrency)

    @property
    def name(self) -> str:
        return self.spec.name

    async def complete(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> Completion:
        self.calls += 1
        if self.fail:
            await asyncio.sleep(self.fail_after_s)
            raise BackendError(f"{self.name}: simulated outage")
        delay = self.latency_s + self._rng.uniform(0, self.jitter_s)
        if self._slots is None:
            await asyncio.sleep(delay)
        else:
            async with self._slots:
                await asyncio.sleep(delay)
        prompt = "\n".join(m.content for m in messages)
        digest = hashlib.sha256(prompt.encode()).hexdigest()[:8]
        i, o = estimate_tokens(prompt), min(self.output_tokens, max_tokens)
        price = self.spec.price
        cost = None if price is None else (i * price.input + o * price.output) / 1_000_000
        return Completion(
            text=f"[{self.name}] answer {digest}",
            model=self.spec.model_id,
            input_tokens=i,
            output_tokens=o,
            latency_ms=delay * 1000,
            cost_usd=cost,
        )

    async def stream(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> AsyncIterator[str | Completion]:
        """The same answer, word by word. ``fail_mid_stream`` breaks it after the first word."""
        c = await self.complete(messages, max_tokens=max_tokens, temperature=temperature)
        words = c.text.split(" ")
        for n, word in enumerate(words):
            if n and self.token_delay_s:
                await asyncio.sleep(self.token_delay_s)
            yield word if n == 0 else " " + word
            if self.fail_mid_stream:
                raise BackendError(f"{self.name}: connection dropped")
        yield c
