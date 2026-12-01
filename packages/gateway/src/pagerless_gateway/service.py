"""The Gateway core: one request in, one completion out, with every policy applied.

Order of work for a request:
1. pick the chain of backends (route table or ``auto``)
2. check the per-request budget, then reserve tokens from the client's bucket (429 if empty)
3. look in the semantic cache (a hit skips the model entirely)
4. walk the chain: skip backends whose breaker is open or whose request budget is spent,
   call the next, fall through on failure
5. store the answer, settle the client's token reservation with real usage

Every step records onto one ``gateway.request`` span so a trace shows what was decided.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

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
from pagerless_gateway.cache import CacheHit, SemanticCache, scope_key
from pagerless_gateway.config import GatewayConfig
from pagerless_gateway.errors import (
    AllBackendsFailedError,
    BackendError,
    OverBudgetError,
    RateLimitedError,
)
from pagerless_gateway.limiter import ClientLimiter, TokenBucket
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


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        backends: Mapping[str, Backend],
        cache: SemanticCache | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._backends = backends
        self._cache = cache if config.cache.enabled else None
        self._limiter = (
            ClientLimiter(config.limits.tokens_per_minute, config.limits.burst_tokens, clock)
            if config.limits.enabled
            else None
        )
        self._breakers = {
            b.name: CircuitBreaker(
                config.breaker.failure_threshold, config.breaker.cooldown_s, clock
            )
            for b in config.backends
        }
        self._rpm = {
            b.name: TokenBucket(b.rpm / 60.0, max(1.0, b.rpm / 6), clock)
            for b in config.backends
            if b.rpm
        }
        self.counters = Counters()

    def breaker_states(self) -> dict[str, str]:
        return {n: b.state for n, b in self._breakers.items()}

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
                result = await self._handle(messages, model, client, max_tokens, temperature)
            except RateLimitedError:
                self.counters.rate_limited += 1
                s.set_attribute("pagerless.rate_limited", True)
                raise
            except Exception:
                self.counters.failures += 1
                raise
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
            return result

    async def _handle(
        self,
        messages: list[ChatMessage],
        model: str,
        client: str,
        max_tokens: int,
        temperature: float,
    ) -> GatewayResult:
        route = resolve(self.config, model, messages)
        est_input = prompt_tokens(messages)
        self._check_budget(route.chain, est_input, max_tokens)

        reserved = est_input + max_tokens
        if self._limiter is not None:
            wait = self._limiter.reserve(client, reserved)
            if wait > 0:
                raise RateLimitedError(client, wait)
        try:
            result = await self._serve(route, messages, model, max_tokens, temperature)
        except BaseException:
            if self._limiter is not None:
                self._limiter.settle(client, reserved, 0)
            raise
        if self._limiter is not None:
            used = result.completion.input_tokens + result.completion.output_tokens
            self._limiter.settle(client, reserved, 0 if result.cache.startswith("hit") else used)
        return result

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

    def _cacheable(self, temperature: float) -> bool:
        return self._cache is not None and (
            temperature == 0 or self.config.cache.cache_nonzero_temperature
        )

    async def _serve(
        self,
        route: Route,
        messages: list[ChatMessage],
        model: str,
        max_tokens: int,
        temperature: float,
    ) -> GatewayResult:
        scope = text = None
        # Multi-turn conversations (agent loops) are never cached: the embedder sees only the
        # first ~512 tokens, which barely change between steps, so a semantic hit would
        # return an earlier step's reply.
        multi_turn = any(m.role is Role.ASSISTANT for m in messages)
        if self._cache is not None and self._cacheable(temperature) and not multi_turn:
            system = "\n\n".join(m.content for m in messages if m.role is Role.SYSTEM)
            text = "\n".join(
                f"{m.role.value}: {m.content}" for m in messages if m.role is not Role.SYSTEM
            )
            scope = scope_key(model, system, temperature)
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
            if hit is not None:
                self.counters.cache_hits += 1
                saved = hit.completion.cost_usd
                c = hit.completion.model_copy(
                    update={
                        "cached": True,
                        "latency_ms": 0.0,
                        "cost_usd": None if saved is None else 0.0,  # a hit costs nothing
                    }
                )
                return GatewayResult(c, route.logical, None, route.decision, f"hit-{hit.kind}", [])
            self.counters.cache_misses += 1
        cache_state = "miss" if scope is not None else "bypass"

        skipped: list[str] = []
        for name in route.chain:
            breaker = self._breakers[name]
            if not breaker.allow():
                skipped.append(f"{name}: circuit open")
                continue
            rpm = self._rpm.get(name)
            if rpm is not None and rpm.try_take(1) > 0:
                skipped.append(f"{name}: over its request quota")
                continue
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
                retryable = e.retryable if isinstance(e, BackendError) else True
                if retryable:
                    breaker.record_failure()
                skipped.append(f"{name}: {e or 'timeout'}")
                continue
            breaker.record_success()
            self.counters.by_backend[name] = self.counters.by_backend.get(name, 0) + 1
            if skipped:
                self.counters.fallbacks += 1
            if scope is not None and text is not None and self._cache is not None:
                await asyncio.to_thread(self._cache.put, scope, text, completion)
            return GatewayResult(
                completion, route.logical, name, route.decision, cache_state, skipped
            )
        raise AllBackendsFailedError(route.chain, skipped)
