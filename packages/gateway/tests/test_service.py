from __future__ import annotations

import fakeredis
import pytest

from pagerless_core import ChatMessage, Role
from pagerless_core.model_client import ModelRefusedError
from pagerless_gateway.cache import SemanticCache
from pagerless_gateway.config import CacheSettings, LimitSettings
from pagerless_gateway.errors import (
    AllBackendsFailedError,
    BackendError,
    OverBudgetError,
    RateLimitedError,
)
from pagerless_gateway.limiter import RedisBuckets
from pagerless_gateway.service import Gateway, GatewayResult
from pagerless_gateway.testing import BagOfWordsEmbedder, make_config, make_stubs, user

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def gateway(cfg=None, **stub_kw):  # type: ignore[no-untyped-def]
    cfg = cfg or make_config()
    stubs = make_stubs(cfg, **stub_kw)
    cache = SemanticCache(BagOfWordsEmbedder(), threshold=cfg.cache.threshold)
    return Gateway(cfg, stubs, cache), stubs


async def test_route_table_picks_the_named_chain() -> None:
    gw, stubs = gateway()
    r = await gw.complete(user("hi there"), model="judge")
    assert r.backend == "big" and r.route_decision == "route-table"
    assert stubs["small"].calls == 0


async def test_auto_routes_short_prompts_cheap_and_long_ones_to_frontier() -> None:
    gw, _ = gateway(make_config(limits=LimitSettings(enabled=False)))
    short = await gw.complete(user("restart the pod"), model="auto")
    long = await gw.complete(user("word " * 4000), model="auto")
    agent_loop = await gw.complete(
        [ChatMessage(role=Role.USER, content=f"step {i}") for i in range(6)], model="auto"
    )
    assert short.backend == "small" and short.route_decision == "auto:cheap"
    assert long.backend == "big" and "prompt" in long.route_decision
    assert agent_loop.backend == "big" and "turns" in agent_loop.route_decision


async def test_cache_hit_skips_the_backend_and_costs_nothing() -> None:
    gw, stubs = gateway()
    first = await gw.complete(user("how do I fix pool exhaustion"), model="copilot-answer")
    second = await gw.complete(user("how do I fix pool exhaustion"), model="copilot-answer")
    assert first.cache == "miss" and second.cache == "hit-exact"
    assert second.completion.cached and stubs["small"].calls == 1
    assert first.completion.cost_usd and second.completion.cost_usd == 0.0
    assert gw.counters.cache_hits == 1 and gw.counters.cache_misses == 1


async def test_semantic_hit_on_paraphrase() -> None:
    gw, stubs = gateway()
    await gw.complete(
        user("how do I fix postgres connection pool exhaustion"), model="copilot-answer"
    )
    r = await gw.complete(
        user("how to fix postgres connection pool exhaustion?"), model="copilot-answer"
    )
    assert r.cache == "hit-semantic" and stubs["small"].calls == 1


async def test_nonzero_temperature_bypasses_the_cache() -> None:
    gw, stubs = gateway()
    await gw.complete(user("same"), model="copilot-answer", temperature=0.7)
    r = await gw.complete(user("same"), model="copilot-answer", temperature=0.7)
    assert r.cache == "bypass" and stubs["small"].calls == 2


async def test_agent_loop_conversations_bypass_the_cache() -> None:
    gw, stubs = gateway()
    turns = [
        ChatMessage(role=Role.USER, content="incident: pool saturated"),
        ChatMessage(role=Role.ASSISTANT, content='{"action": "call_tool"}'),
        ChatMessage(role=Role.USER, content="result: pool 10/10"),
    ]
    await gw.complete(turns, model="judge")
    r = await gw.complete(turns, model="judge")
    assert r.cache == "bypass" and stubs["big"].calls == 2


async def test_sift_route_is_never_cached() -> None:
    routes = {**make_config().routes, "sift": ["small"]}
    gw, stubs = gateway(make_config(routes=routes))
    await gw.complete(user("checkout pool exhausted"), model="sift")
    r = await gw.complete(user("checkout pool exhausted"), model="sift")
    assert r.cache == "bypass" and stubs["small"].calls == 2


async def test_cache_disabled_in_config() -> None:
    cfg = make_config(cache=CacheSettings(enabled=False))
    gw, stubs = gateway(cfg)
    await gw.complete(user("same"), model="copilot-answer")
    r = await gw.complete(user("same"), model="copilot-answer")
    assert r.cache == "bypass" and stubs["small"].calls == 2


async def test_falls_back_when_the_first_backend_fails() -> None:
    gw, stubs = gateway()
    stubs["small"].fail = True
    r = await gw.complete(user("hello"), model="auto")
    assert r.backend == "big" and "small" in r.fallbacks[0]
    assert gw.counters.fallbacks == 1


async def test_breaker_stops_calling_a_dead_backend() -> None:
    gw, stubs = gateway(make_config(cache=CacheSettings(enabled=False)))
    stubs["small"].fail = True
    for i in range(5):
        await gw.complete(user(f"q{i}"), model="auto")
    assert stubs["small"].calls == 2  # threshold is 2, then the circuit opens
    assert gw.breaker_states()["small"] == "open"


async def test_all_backends_failing_raises() -> None:
    gw, stubs = gateway()
    for s in stubs.values():
        s.fail = True
    with pytest.raises(AllBackendsFailedError):
        await gw.complete(user("hello"), model="auto")


async def test_refusal_is_not_retried_elsewhere() -> None:
    gw, stubs = gateway()

    async def refuse(*a: object, **k: object) -> None:
        raise ModelRefusedError("no")

    stubs["small"].complete = refuse  # type: ignore[method-assign]
    with pytest.raises(ModelRefusedError):
        await gw.complete(user("hello"), model="auto")
    assert stubs["big"].calls == 0


async def test_client_over_budget_gets_rate_limited_and_others_are_unaffected() -> None:
    gw, _ = gateway(output_tokens=1000)  # burst is 2000; each call really uses ~1000
    await gw.complete(user("a"), model="copilot-answer", client="greedy", max_tokens=1500)
    with pytest.raises(RateLimitedError) as e:
        await gw.complete(user("b"), model="copilot-answer", client="greedy", max_tokens=1500)
    assert e.value.retry_after_s > 0
    await gw.complete(user("c"), model="copilot-answer", client="polite", max_tokens=1500)
    assert gw.counters.rate_limited == 1


async def test_unused_reservation_is_refunded() -> None:
    gw, _ = gateway()
    # Stub uses ~125 tokens; without the refund the second call would exceed the burst.
    for i in range(3):
        await gw.complete(user(f"q{i} distinct words {i}"), model="copilot-answer", client="c")


async def test_per_request_cost_budget() -> None:
    cfg = make_config(limits=LimitSettings(max_request_cost_usd=0.001))
    gw, _ = gateway(cfg)
    with pytest.raises(OverBudgetError):
        await gw.complete(user("hi"), model="judge", max_tokens=1000)


async def test_backend_request_quota_triggers_fallback() -> None:
    cfg = make_config()
    small = cfg.backends[0].model_copy(update={"rpm": 6})  # bucket holds 1 request
    cfg = cfg.model_copy(update={"backends": [small, cfg.backends[1]]})
    gw, _ = gateway(cfg)
    await gw.complete(user("one"), model="auto")
    r = await gw.complete(user("two"), model="auto")
    assert r.backend == "big" and "quota" in r.fallbacks[0]


async def collect(gw: Gateway, text: str, model: str = "copilot-answer"):  # type: ignore[no-untyped-def]
    adm = await gw.admit(user(text), model=model, client="c", max_tokens=100)
    pieces, final = [], None
    async for ev in gw.stream(adm, user(text), max_tokens=100, temperature=0.0):
        if isinstance(ev, str):
            pieces.append(ev)
        else:
            final = ev
    assert isinstance(final, GatewayResult)
    return pieces, final


async def test_stream_yields_pieces_then_result_and_caches_it() -> None:
    gw, stubs = gateway()
    pieces, final = await collect(gw, "why is the pool exhausted")
    assert len(pieces) > 1 and "".join(pieces) == final.completion.text
    assert final.backend == "small" and final.cache == "miss"
    again_pieces, again = await collect(gw, "why is the pool exhausted")
    assert again.cache == "hit-exact" and again_pieces == [final.completion.text]
    assert stubs["small"].calls == 1


async def test_stream_falls_back_before_the_first_piece() -> None:
    cfg = make_config()
    stubs = make_stubs(cfg)
    stubs["small"].fail = True
    gw = Gateway(cfg, stubs)
    _, final = await collect(gw, "hello", model="cheap")
    assert final.backend == "big" and final.fallbacks[0].startswith("small")


async def test_stream_failure_after_first_piece_is_an_error_not_a_fallback() -> None:
    cfg = make_config()
    stubs = make_stubs(cfg)
    stubs["small"].fail_mid_stream = True
    gw = Gateway(cfg, stubs)
    with pytest.raises(BackendError, match="mid-stream"):
        await collect(gw, "hello", model="cheap")
    assert stubs["big"].calls == 0


async def test_stream_settles_the_reservation() -> None:
    cfg = make_config(limits=LimitSettings(tokens_per_minute=0.06, burst_tokens=300))
    gw = Gateway(cfg, make_stubs(cfg, output_tokens=5))
    for _ in range(5):  # each reserves ~101 tokens but uses ~8; without refunds the 3rd fails
        await collect(gw, "hi")


async def test_rate_limits_are_shared_across_replicas_through_redis() -> None:
    cfg = make_config(limits=LimitSettings(tokens_per_minute=0.06, burst_tokens=300))
    server = fakeredis.FakeServer()
    replicas = [
        Gateway(cfg, make_stubs(cfg), buckets=RedisBuckets(fakeredis.FakeAsyncRedis(server=server)))
        for _ in range(2)
    ]
    await replicas[0].complete(user("one"), model="judge", client="c", max_tokens=200)
    with pytest.raises(RateLimitedError):  # replica 1 sees replica 0's spend
        await replicas[1].complete(user("two"), model="judge", client="c", max_tokens=200)
