"""The Gateway core: one request in, one completion out, with every policy applied.

Order of work for a request:
1. pick the chain of backends (route table or ``auto``)
2. check the per-request budget, then reserve tokens from the client's bucket (429 if empty)
3. look in the semantic cache (a hit skips the model entirely)
4. walk the chain: skip backends whose breaker is open or whose request budget is spent,
   call the next, fall through on failure
5. store the answer, settle the client's token reservation with real usage

Every step records onto one ``gateway.request`` span so a trace shows what was decided.

``stream`` runs the same steps but yields text as the backend produces it. Fallback still
works until the first piece of text has been sent; after that a failure ends the stream with
an error, because two models' half-answers cannot be spliced together.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field

from opentelemetry.trace import Span

from pagerless_core import ChatMessage, Completion, Role
from pagerless_core.model_client import ModelRefusedError
from pagerless_core.tracing import (
    CACHE_HIT,
    COST_USD,
    INPUT_TOKENS,
    LOGICAL_MODEL,
    OUTPUT_TOKENS,
    SpanKind,
    set_attributes,
    span,
)
from pagerless_gateway.backends import Backend
from pagerless_gateway.breaker import CircuitBreaker
from pagerless_gateway.cache import Cache, CacheHit, scope_key
from pagerless_gateway.config import GatewayConfig
from pagerless_gateway.errors import (
    AllBackendsFailedError,
    BackendError,
    OverBudgetError,
    RateLimitedError,
)
from pagerless_gateway.limiter import Buckets, MemoryBuckets
from pagerless_gateway.router import Route, prompt_tokens, resolve


@dataclass
class Counters:
    """Cheap running totals for ``/stats``; the real dashboards come from spans."""

    requests: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    rate_limited: int = 0
    fallbacks: int = 0
    failures: int = 0
    by_backend: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class GatewayResult:
    completion: Completion
    logical_model: str
    backend: str | None
    """Backend that served it; None for a cache hit."""
    route_decision: str
    cache: str  # "hit-exact", "hit-semantic", "miss", "bypass"
    fallbacks: list[str]
    """Backends tried and skipped before the one that served, with the reason."""


@dataclass(frozen=True)
class Admission:
    """A request that passed the budget check and holds a token reservation."""

    route: Route
    model: str
    client: str
    reserved: int


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        backends: Mapping[str, Backend],
        cache: Cache | None = None,
        clock: Callable[[], float] = time.monotonic,
        buckets: Buckets | None = None,
    ) -> None:
        """``buckets`` holds the client and per-backend rate limits: in memory by default,
        ``RedisBuckets`` to share them across replicas."""
        self.config = config
        self._backends = backends
        self._cache = cache if config.cache.enabled else None
        self._buckets = buckets or MemoryBuckets(clock)
        lim = config.limits
        self._client_rate = (lim.tokens_per_minute / 60.0, lim.burst_tokens)
        self._breakers = {
            b.name: CircuitBreaker(
                config.breaker.failure_threshold, config.breaker.cooldown_s, clock
            )
            for b in config.backends
        }
        self._rpm = {b.name: (b.rpm / 60.0, max(1.0, b.rpm / 6)) for b in config.backends if b.rpm}
        self.counters = Counters()

    def breaker_states(self) -> dict[str, str]:
        return {n: b.state for n, b in self._breakers.items()}

    # --- Admission: route, budget, client tokens ---------------------------------------------

    async def admit(
        self, messages: list[ChatMessage], *, model: str, client: str, max_tokens: int
    ) -> Admission:
        """Pick the route and reserve the worst case from the client's bucket. Raises
        ``KeyError`` (unknown model), ``OverBudgetError`` or ``RateLimitedError``."""
        route = resolve(self.config, model, messages)
        est_input = prompt_tokens(messages)
        self._check_budget(route.chain, est_input, max_tokens)
        reserved = est_input + max_tokens
        if self.config.limits.enabled:
            wait = await self._buckets.take(f"client:{client}", reserved, *self._client_rate)
            if wait == float("inf"):
                raise OverBudgetError(
                    f"request reserves {reserved} tokens, more than a client's burst of "
                    f"{self.config.limits.burst_tokens:.0f}; lower max_tokens"
                )
            if wait > 0:
                self.counters.rate_limited += 1
                raise RateLimitedError(client, wait)
        return Admission(route, model, client, reserved)

    async def _settle(self, adm: Admission, used: int) -> None:
        """Give back what the request reserved but did not use."""
        if self.config.limits.enabled:
            await self._buckets.refund(
                f"client:{adm.client}", adm.reserved - used, *self._client_rate
            )

    def _check_budget(self, chain: list[str], est_input: int, max_tokens: int) -> None:
        limit = self.config.limits.max_request_cost_usd
        if not self.config.limits.enabled or limit is None:
            return
        price = self.config.backend(chain[0]).price
        if price is None:
            return
        worst = (est_input * price.input + max_tokens * price.output) / 1_000_000
        if worst > limit:
            raise OverBudgetError(f"worst-case cost ${worst:.4f} exceeds the ${limit:.2f} budget")

    # --- Non-streaming ------------------------------------------------------------------------

    async def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        client: str = "anonymous",
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> GatewayResult:
        self.counters.requests += 1
        with span(
            "gateway.request", SpanKind.LLM, {LOGICAL_MODEL: model, "pagerless.client": client}
        ) as s:
            try:
                adm = await self.admit(messages, model=model, client=client, max_tokens=max_tokens)
            except RateLimitedError:
                s.set_attribute("pagerless.rate_limited", True)
                raise
            except Exception:
                self.counters.failures += 1
                raise
            try:
                result = await self._serve(adm, messages, max_tokens, temperature)
            except BaseException:
                self.counters.failures += 1
                await self._settle(adm, 0)
                raise
            await self._settle(adm, _used(result))
            _record(s, result)
            return result

    async def _serve(
        self, adm: Admission, messages: list[ChatMessage], max_tokens: int, temperature: float
    ) -> GatewayResult:
        scope, text, hit = await self._lookup(adm, messages, temperature)
        if hit is not None:
            return hit
        cache_state = "miss" if scope is not None else "bypass"
        skipped: list[str] = []
        for name in adm.route.chain:
            if (reason := await self._unavailable(name)) is not None:
                skipped.append(reason)
                continue
            breaker = self._breakers[name]
            spec = self.config.backend(name)
            try:
                with span(f"gateway.backend {name}", SpanKind.LLM, {"pagerless.backend": name}):
                    completion = await asyncio.wait_for(
                        self._backends[name].complete(
                            messages, max_tokens=max_tokens, temperature=temperature
                        ),
                        timeout=spec.timeout_s,
                    )
            except ModelRefusedError:
                breaker.record_success()  # the backend is healthy; it declined the content
                raise
            except (BackendError, TimeoutError) as e:
                self._record_failure(name, e)
                skipped.append(f"{name}: {e or 'timeout'}")
                continue
            return await self._served(adm, name, completion, scope, text, cache_state, skipped)
        raise AllBackendsFailedError(adm.route.chain, skipped)

    # --- Streaming ----------------------------------------------------------------------------

    async def stream(
        self, adm: Admission, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> AsyncIterator[str | GatewayResult]:
        """Yield text pieces, then one final ``GatewayResult`` (its completion holds the whole
        text and usage). Call ``admit`` first. A cache hit yields the cached text in one piece.
        Raises ``AllBackendsFailedError`` if no backend produced any text, and ``BackendError``
        if one failed part-way through."""
        self.counters.requests += 1
        used = 0
        with span(
            "gateway.request",
            SpanKind.LLM,
            {LOGICAL_MODEL: adm.model, "pagerless.client": adm.client, "pagerless.stream": True},
        ) as s:
            try:
                scope, text, hit = await self._lookup(adm, messages, temperature)
                if hit is not None:
                    yield hit.completion.text
                    _record(s, hit)
                    yield hit
                    return
                cache_state = "miss" if scope is not None else "bypass"
                skipped: list[str] = []
                for name in adm.route.chain:
                    if (reason := await self._unavailable(name)) is not None:
                        skipped.append(reason)
                        continue
                    spec = self.config.backend(name)
                    started = False
                    completion: Completion | None = None
                    t0 = time.perf_counter()
                    try:
                        with span(
                            f"gateway.backend {name}", SpanKind.LLM, {"pagerless.backend": name}
                        ) as bs:
                            gen = self._backends[name].stream(
                                messages, max_tokens=max_tokens, temperature=temperature
                            )
                            async with asyncio.timeout(spec.timeout_s):
                                async for piece in gen:
                                    if isinstance(piece, str):
                                        if not started:
                                            ttft = (time.perf_counter() - t0) * 1000
                                            bs.set_attribute("pagerless.ttft_ms", ttft)
                                            s.set_attribute("pagerless.ttft_ms", ttft)
                                        started = True
                                        yield piece
                                    else:
                                        completion = piece
                            if completion is None:
                                raise BackendError(f"{name}: stream ended without usage")
                    except ModelRefusedError:
                        self._breakers[name].record_success()
                        raise
                    except (BackendError, TimeoutError) as e:
                        self._record_failure(name, e)
                        if started:
                            raise BackendError(f"{name} failed mid-stream: {e or 'timeout'}") from e
                        skipped.append(f"{name}: {e or 'timeout'}")
                        continue
                    result = await self._served(
                        adm, name, completion, scope, text, cache_state, skipped
                    )
                    used = _used(result)
                    _record(s, result)
                    yield result
                    return
                raise AllBackendsFailedError(adm.route.chain, skipped)
            except BaseException:
                self.counters.failures += 1
                raise
            finally:
                await self._settle(adm, used)

    # --- Shared steps -------------------------------------------------------------------------

    def _cacheable(self, temperature: float) -> bool:
        return self._cache is not None and (
            temperature == 0 or self.config.cache.cache_nonzero_temperature
        )

    async def _lookup(
        self, adm: Admission, messages: list[ChatMessage], temperature: float
    ) -> tuple[str | None, str | None, GatewayResult | None]:
        """(scope, text, hit). Scope and text are None when the request bypasses the cache."""
        # Multi-turn conversations (agent loops) are never cached: the embedder sees only the
        # first ~512 tokens, which barely change between steps, so a semantic hit would
        # return an earlier step's reply.
        multi_turn = any(m.role is Role.ASSISTANT for m in messages)
        skip = adm.route.logical in self.config.cache.skip_routes
        if self._cache is None or not self._cacheable(temperature) or multi_turn or skip:
            return None, None, None
        system = "\n\n".join(m.content for m in messages if m.role is Role.SYSTEM)
        text = "\n".join(
            f"{m.role.value}: {m.content}" for m in messages if m.role is not Role.SYSTEM
        )
        scope = scope_key(adm.model, system, temperature)
        with span("gateway.cache.lookup") as cs:
            hit: CacheHit | None = await asyncio.to_thread(self._cache.get, scope, text)
            set_attributes(
                cs,
                {
                    "pagerless.cache": "hit" if hit else "miss",
                    "pagerless.cache.similarity": hit.similarity if hit else None,
                    "pagerless.cache.kind": hit.kind if hit else None,
                },
            )
        if hit is None:
            self.counters.cache_misses += 1
            return scope, text, None
        self.counters.cache_hits += 1
        saved = hit.completion.cost_usd
        c = hit.completion.model_copy(
            update={
                "cached": True,
                "latency_ms": 0.0,
                "cost_usd": None if saved is None else 0.0,  # a hit costs nothing
            }
        )
        route = adm.route
        result = GatewayResult(c, route.logical, None, route.decision, f"hit-{hit.kind}", [])
        return scope, text, result

    async def _unavailable(self, name: str) -> str | None:
        """Why ``name`` must be skipped right now, or None if it may be called."""
        if not self._breakers[name].allow():
            return f"{name}: circuit open"
        rpm = self._rpm.get(name)
        if rpm is not None and await self._buckets.take(f"backend:{name}", 1, *rpm) > 0:
            return f"{name}: over its request quota"
        return None

    def _record_failure(self, name: str, e: BaseException) -> None:
        retryable = e.retryable if isinstance(e, BackendError) else True
        if retryable:
            self._breakers[name].record_failure()

    async def _served(
        self,
        adm: Admission,
        name: str,
        completion: Completion,
        scope: str | None,
        text: str | None,
        cache_state: str,
        skipped: list[str],
    ) -> GatewayResult:
        self._breakers[name].record_success()
        self.counters.by_backend[name] = self.counters.by_backend.get(name, 0) + 1
        if skipped:
            self.counters.fallbacks += 1
        if scope is not None and text is not None and self._cache is not None:
            await asyncio.to_thread(self._cache.put, scope, text, completion)
        route = adm.route
        return GatewayResult(completion, route.logical, name, route.decision, cache_state, skipped)


def _used(result: GatewayResult) -> int:
    """Tokens a request really spent from its client's bucket (a cache hit spends none)."""
    if result.cache.startswith("hit"):
        return 0
    return result.completion.input_tokens + result.completion.output_tokens


def _record(s: Span, result: GatewayResult) -> None:
    c = result.completion
    set_attributes(
        s,
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.response.model": c.model,
            INPUT_TOKENS: c.input_tokens,
            OUTPUT_TOKENS: c.output_tokens,
            COST_USD: c.cost_usd,
            CACHE_HIT: result.cache.startswith("hit"),
            "pagerless.cache": result.cache,
            "pagerless.route": result.route_decision,
            "pagerless.backend": result.backend,
            "pagerless.fallbacks": result.fallbacks or None,
            "llm.model_name": c.model,
            "llm.token_count.prompt": c.input_tokens,
            "llm.token_count.completion": c.output_tokens,
        },
    )
