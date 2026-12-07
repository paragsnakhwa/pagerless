"""Load tests and calibration for the Gateway, against stub backends (no free-tier quota).

    uv run python -m pagerless_gateway.loadtest calibrate     # cache threshold sweep (bge-small)
    uv run python -m pagerless_gateway.loadtest routing       # cheap vs frontier routing
    uv run python -m pagerless_gateway.loadtest cache         # cache off / exact / semantic
    uv run python -m pagerless_gateway.loadtest limits        # greedy client vs polite client
    uv run python -m pagerless_gateway.loadtest fallback      # a backend dies mid-run
    uv run python -m pagerless_gateway.loadtest overhead      # what the Gateway itself adds
    uv run python -m pagerless_gateway.loadtest redis         # two replicas: memory vs Redis
    uv run python -m pagerless_gateway.loadtest stream        # time to first token overhead
    uv run python -m pagerless_gateway.loadtest all

Each run starts the real Gateway over HTTP in its own process (so the load generator and the
server do not share a Python interpreter), points it at ``StubBackend``s whose latency, token
counts and prices are configurable, and writes ``results/<name>.json``. Stub latencies model
real models but are *assumptions*; costs use real list prices at stub token counts. The numbers
therefore measure what the Gateway does (cache hits, routing, fallback, limits, overhead), not
what any provider does. ``calibrate`` uses the real bge-small embedder on real questions.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import multiprocessing as mp
import random
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import Request

from pagerless_gateway.app import create_app
from pagerless_gateway.backends import Backend, build_backend
from pagerless_gateway.cache import SemanticCache
from pagerless_gateway.config import (
    AutoSettings,
    BackendSpec,
    BreakerSettings,
    CacheSettings,
    GatewayConfig,
    LimitSettings,
    Price,
)
from pagerless_gateway.stub import StubBackend

HERE = Path(__file__).resolve()
PKG_ROOT = HERE.parents[2]  # packages/gateway
PROBES = PKG_ROOT / "loadtest" / "cache_probes.json"
RESULTS = PKG_ROOT / "results"
GOLDEN = HERE.parents[4] / "packages/bench/data/golden/v1.jsonl"

# List prices (USD per million tokens) of the two models the real default config routes to.
CHEAP_PRICE = Price(input=0.25, output=1.50)  # gemini-3.1-flash-lite
FRONTIER_PRICE = Price(input=1.50, output=9.00)  # gemini-3.5-flash
# Stub latencies: set from a few real calls through the Gateway (see README); override with flags.
CHEAP_LATENCY_S = 0.8
FRONTIER_LATENCY_S = 2.0


def make_config(
    *,
    cache: CacheSettings | None = None,
    limits: LimitSettings | None = None,
    breaker: BreakerSettings | None = None,
    routes: dict[str, list[str]] | None = None,
    redis_url: str | None = None,
) -> GatewayConfig:
    def spec(name: str, price: Price) -> BackendSpec:
        return BackendSpec(
            name=name, kind="openai-compat", model_id=name, base_url="http://stub",
            price=price, timeout_s=30,
        )  # fmt: skip

    cfg = GatewayConfig(
        backends=[spec("cheap", CHEAP_PRICE), spec("frontier", FRONTIER_PRICE)],
        routes={
            "cheap": ["cheap", "frontier"],
            "frontier": ["frontier", "cheap"],
            "copilot-answer": ["cheap", "frontier"],
            "judge": ["frontier"],
            "cheap-only": ["cheap"],
            **(routes or {}),
        },
        cache=cache or CacheSettings(enabled=False),
        limits=limits or LimitSettings(enabled=False),
        breaker=breaker or BreakerSettings(),
        auto=AutoSettings(),
        redis_url=redis_url,
    )
    cfg.validate_routes()
    return cfg


# --- Server process ---------------------------------------------------------------------------


def _serve(
    port: int, cfg_json: str, stub_params: dict[str, dict[str, Any]], bge: bool
) -> None:  # pragma: no cover - runs in a child process
    import uvicorn

    cfg = GatewayConfig.model_validate_json(cfg_json)
    # Backends named in ``stub_params`` are stubs; the rest are real (vLLM, Gemini).
    stub_map = {b.name: StubBackend(b, **stub_params[b.name]) for b in cfg.backends
                if b.name in stub_params}  # fmt: skip
    backends: dict[str, Backend] = {
        b.name: stub_map[b.name] if b.name in stub_map else build_backend(b) for b in cfg.backends
    }
    embedder: Any = None
    if cfg.cache.enabled and bge:
        from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder

        embedder = SentenceTransformerEmbedder()
    elif cfg.cache.enabled:
        from pagerless_gateway.testing import BagOfWordsEmbedder

        embedder = BagOfWordsEmbedder()
    app = create_app(cfg, backends, embedder)

    @app.post("/_stub/{name}")
    async def set_stub(name: str, request: Request) -> dict[str, Any]:
        stub_map[name].fail = bool((await request.json())["fail"])
        return {"name": name, "fail": stub_map[name].fail, "calls": stub_map[name].calls}

    @app.get("/_stub")
    async def stub_calls() -> dict[str, int]:
        return {n: s.calls for n, s in stub_map.items()}

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


class Server:
    def __init__(
        self,
        cfg: GatewayConfig,
        stub_params: dict[str, dict[str, Any]],
        port: int = 8191,
        *,
        bge: bool = True,
    ) -> None:
        """``bge=False`` caches with a bag-of-words embedder: for runs that measure sharing or
        overhead, not semantic quality, so they need no torch."""
        self.url = f"http://127.0.0.1:{port}"
        ctx = mp.get_context("spawn")
        self._proc = ctx.Process(
            target=_serve, args=(port, cfg.model_dump_json(), stub_params, bge)
        )

    async def __aenter__(self) -> Server:
        self._proc.start()
        async with httpx.AsyncClient() as http:
            for _ in range(600):
                try:
                    if (await http.get(self.url + "/healthz")).status_code == 200:
                        return self
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.5)
        raise RuntimeError("gateway did not start")

    async def __aexit__(self, *exc: object) -> None:
        self._proc.terminate()
        self._proc.join(5)


# --- Load generator ---------------------------------------------------------------------------


@dataclass
class Req:
    client: str
    model: str
    text: str
    max_tokens: int = 256
    expect: tuple[str, ...] = ()
    """Digests of answers that count as correct (for cache false-hit scoring)."""


@dataclass
class Result:
    t: float
    latency_s: float
    status: int
    client: str
    backend: str | None = None
    cache: str | None = None
    cost_usd: float | None = None
    correct: bool | None = None
    similarity: float | None = None


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


async def send(http: httpx.AsyncClient, req: Req, t0: float) -> Result:
    start = time.perf_counter()
    r = await http.post(
        "/v1/chat/completions",
        json={
            "model": req.model,
            "messages": [{"role": "user", "content": req.text}],
            "max_tokens": req.max_tokens,
        },
        headers={"x-client-id": req.client},
    )
    latency = time.perf_counter() - start
    res = Result(t=start - t0, latency_s=latency, status=r.status_code, client=req.client)
    if r.status_code == 200:
        data = r.json()
        meta = data["pagerless"]
        res.backend, res.cache, res.cost_usd = meta["backend"], meta["cache"], meta["cost_usd"]
        if req.expect:
            m = re.search(r"answer (\w+)$", data["choices"][0]["message"]["content"])
            res.correct = bool(m and m.group(1) in req.expect)
    return res


async def closed_loop(
    url: str,
    workers: int,
    next_req: Callable[[int, float], Req | None],
    *,
    duration_s: float | None = None,
    think_s: Callable[[int], float] = lambda _w: 0.0,
    events: list[tuple[float, Callable[[httpx.AsyncClient], Awaitable[None]]]] | None = None,
) -> list[Result]:
    """``workers`` clients each send a request, wait for the answer, repeat. ``next_req(worker,
    elapsed)`` returns the next request or None to stop. ``events`` run at given seconds."""
    results: list[Result] = []
    limits = httpx.Limits(max_connections=workers + 10)
    async with httpx.AsyncClient(base_url=url, limits=limits, timeout=120) as http:
        t0 = time.perf_counter()

        async def worker(w: int) -> None:
            while (req := next_req(w, time.perf_counter() - t0)) is not None:
                results.append(await send(http, req, t0))
                if (pause := think_s(w)) > 0:
                    await asyncio.sleep(pause)

        async def event(at: float, fn: Callable[[httpx.AsyncClient], Awaitable[None]]) -> None:
            await asyncio.sleep(at)
            await fn(http)

        await asyncio.gather(
            *(worker(w) for w in range(workers)), *(event(a, f) for a, f in events or [])
        )
    return results


def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


def summarize(rs: list[Result]) -> dict[str, Any]:
    ok = [r for r in rs if r.status == 200]
    lat = [r.latency_s * 1000 for r in ok]
    cost = sum(r.cost_usd or 0.0 for r in ok)
    cache = [r.cache for r in ok if r.cache is not None]
    hits = sum(c.startswith("hit") for c in cache)
    scored = [r for r in ok if r.correct is not None]
    return {
        "requests": len(rs),
        "ok": len(ok),
        "errors_5xx": sum(r.status >= 500 for r in rs),
        "rate_limited_429": sum(r.status == 429 for r in rs),
        "p50_ms": round(pct(lat, 0.5), 1),
        "p95_ms": round(pct(lat, 0.95), 1),
        "cost_usd": round(cost, 6),
        "cost_per_1k_usd": round(cost / max(len(ok), 1) * 1000, 4),
        "cache_hit_rate": round(hits / len(cache), 3) if cache else None,
        "wrong_answers": sum(not r.correct for r in scored) if scored else None,
        "by_backend": {
            b: sum(r.backend == b for r in ok) for b in sorted({r.backend or "-" for r in ok})
        },
    }


# --- Workloads --------------------------------------------------------------------------------


def golden() -> list[dict[str, Any]]:
    return [json.loads(line) for line in GOLDEN.read_text().splitlines() if line.strip()]


def probes() -> list[dict[str, str]]:
    data: list[dict[str, str]] = json.loads(PROBES.read_text())
    return data


def long_prompt(rng: random.Random, items: list[dict[str, Any]]) -> str:
    """A RAG-style prompt: a question plus about 1,500 tokens of 'retrieved' context."""
    ctx = " ".join(rng.choice(items)["reference_answer"] for _ in range(40))
    return f"Context:\n{ctx}\n\nQuestion: {rng.choice(items)['question']}"


def queue(reqs: list[Req]) -> Callable[[int, float], Req | None]:
    it = iter(reqs)
    return lambda _w, _t: next(it, None)


# --- Experiments ------------------------------------------------------------------------------


def stubs(cheap_s: float, frontier_s: float, **kw: Any) -> dict[str, dict[str, Any]]:
    return {
        "cheap": {"latency_s": cheap_s, "jitter_s": cheap_s * 0.2, "output_tokens": 200, **kw},
        "frontier": {"latency_s": frontier_s, "jitter_s": frontier_s * 0.2, "output_tokens": 200},
    }


async def exp_routing(n: int = 300) -> dict[str, Any]:
    """All traffic to the frontier model vs ``auto`` (70% short prompts, 30% long)."""
    rng = random.Random(1)
    items = golden()
    texts = [
        long_prompt(rng, items) if rng.random() < 0.3 else rng.choice(items)["question"]
        for _ in range(n)
    ]
    out: dict[str, Any] = {}
    for label, model in (("all-frontier", "judge"), ("auto-routing", "auto")):
        async with Server(make_config(), stubs(CHEAP_LATENCY_S, FRONTIER_LATENCY_S)) as srv:
            reqs = [Req("load", model, t) for t in texts]
            out[label] = summarize(await closed_loop(srv.url, 8, queue(reqs)))
    return out


async def exp_cache(n: int = 150) -> dict[str, Any]:
    """Same traffic with the cache off, exact-match only, and semantic at the chosen threshold.

    Each request is the original question (40%), a paraphrase of it (40%) or a near-miss that
    needs a different answer (20%). Two popularity shapes: ``skewed`` (a few questions asked far
    more often, like one incident everyone is asking about) and ``uniform`` (long tail).
    """
    ps = probes()
    settings = {
        "cache-off": CacheSettings(enabled=False),
        "exact-match-only": CacheSettings(enabled=True, threshold=1.01),
        "semantic": CacheSettings(enabled=True, threshold=SEMANTIC_THRESHOLD),
    }
    out: dict[str, Any] = {}
    for shape in ("skewed", "uniform"):
        rng = random.Random(2)
        weights = [1 / (i + 1) if shape == "skewed" else 1.0 for i in range(len(ps))]
        reqs: list[Req] = []
        for _ in range(n):
            p = rng.choices(ps, weights)[0]
            kind = rng.choices(["question", "paraphrase", "near_miss"], [0.4, 0.4, 0.2])[0]
            reqs.append(Req("load", "copilot-answer", p[kind], expect=(digest(p[kind]),)))
        # An original and its paraphrase are the same question: either answer is correct.
        reqs = [Req(r.client, r.model, r.text, expect=_equivalent(r, ps)) for r in reqs]
        for label, cs in settings.items():
            cfg = make_config(cache=cs)
            async with Server(cfg, stubs(CHEAP_LATENCY_S, FRONTIER_LATENCY_S)) as srv:
                rs = await closed_loop(srv.url, 1, queue(list(reqs)))
            row = summarize(rs)
            miss = [r.latency_s * 1000 for r in rs if r.cache in ("miss", "bypass")]
            hit = [r.latency_s * 1000 for r in rs if r.cache and r.cache.startswith("hit")]
            row["miss_p50_ms"] = round(pct(miss, 0.5), 1)
            row["hit_p50_ms"] = round(pct(hit, 0.5), 1) if hit else None
            out[f"{shape} / {label}"] = row
    return out


def _equivalent(req: Req, ps: list[dict[str, str]]) -> tuple[str, ...]:
    """Digests of answers that are right for ``req``: its own, or its twin's if same meaning."""
    for p in ps:
        if req.text in (p["question"], p["paraphrase"]):
            return (digest(p["question"]), digest(p["paraphrase"]))
    return (digest(req.text),)


async def exp_limits(duration_s: float = 20.0) -> dict[str, Any]:
    """A greedy client floods a backend with limited capacity while a polite client works."""
    out: dict[str, Any] = {}
    items = golden()
    rng = random.Random(3)
    limited = LimitSettings(enabled=True, tokens_per_minute=30_000, burst_tokens=5_000)
    for label, limits in (("limiter-off", LimitSettings(enabled=False)), ("limiter-on", limited)):
        cfg = make_config(limits=limits, routes={"copilot-answer": ["cheap"]})
        params = stubs(CHEAP_LATENCY_S, FRONTIER_LATENCY_S)
        params["cheap"]["concurrency"] = 4  # the backend can serve 4 calls at once
        async with Server(cfg, params) as srv:

            def nxt(w: int, t: float) -> Req | None:
                if t > duration_s:
                    return None
                who = "polite" if w == 0 else "greedy"
                return Req(who, "copilot-answer", rng.choice(items)["question"])

            rs = await closed_loop(srv.url, 11, nxt, think_s=lambda w: 0.3 if w == 0 else 0.05)
        out[label] = {
            "polite": summarize([r for r in rs if r.client == "polite"]),
            "greedy": summarize([r for r in rs if r.client == "greedy"]),
        }
    return out


async def exp_fallback(
    duration_s: float = 40.0, outage: tuple[float, float] = (10.0, 28.0)
) -> dict[str, Any]:
    """The cheap backend dies at 10 s (slow failures, like timeouts) and comes back at 28 s."""
    rng = random.Random(4)
    items = golden()
    modes = {
        "no-fallback": (make_config(), "cheap-only"),
        "fallback, no breaker": (
            make_config(breaker=BreakerSettings(failure_threshold=10**9)),
            "auto",
        ),
        "fallback + breaker": (
            make_config(breaker=BreakerSettings(failure_threshold=5, cooldown_s=5)),
            "auto",
        ),
    }
    out: dict[str, Any] = {}
    for label, (cfg, model) in modes.items():
        params = stubs(CHEAP_LATENCY_S, FRONTIER_LATENCY_S)
        params["cheap"]["fail_after_s"] = 1.0

        async def fail(on: bool, http: httpx.AsyncClient) -> None:
            (await http.post("/_stub/cheap", json={"fail": on})).raise_for_status()

        async with Server(cfg, params) as srv:

            def nxt(_w: int, t: float, model: str = model) -> Req | None:
                if t >= duration_s:
                    return None
                return Req("load", model, rng.choice(items)["question"])

            rs = await closed_loop(
                srv.url,
                16,
                nxt,
                events=[
                    (outage[0], lambda h: fail(True, h)),
                    (outage[1], lambda h: fail(False, h)),
                ],
            )
            async with httpx.AsyncClient(base_url=srv.url) as http:
                calls = (await http.get("/_stub")).json()
        during = [r for r in rs if outage[0] <= r.t < outage[1]]
        after_failure = [r for r in during if r.status == 200]
        back = [r for r in rs if r.t >= outage[1] and r.status == 200 and r.backend == "cheap"]
        first_ok = min((r.t for r in after_failure), default=None)
        errors = sum(r.status != 200 for r in during)
        restored = min((r.t for r in back), default=float("nan"))
        served_by_cheap = sum(r.backend == "cheap" for r in rs if r.status == 200)
        out[label] = {
            "during_outage": summarize(during),
            "error_rate_during_outage": round(errors / max(len(during), 1), 3),
            "first_success_s": None if first_ok is None else round(first_ok - outage[0], 2),
            "back_on_cheap_after_restore_s": round(restored - outage[1], 2),
            "calls_to_dead_backend": calls["cheap"] - served_by_cheap,
        }  # fmt: skip
    return out


async def exp_overhead(n: int = 150) -> dict[str, Any]:
    """Latency the Gateway adds on a cache-off request: measured minus the stub's fixed delay."""
    items = golden()
    delay = 0.05
    params = {"cheap": {"latency_s": delay}, "frontier": {"latency_s": delay}}
    rng = random.Random(5)
    async with Server(make_config(), params) as srv:
        reqs = [Req("load", "copilot-answer", rng.choice(items)["question"]) for _ in range(n)]
        s = summarize(await closed_loop(srv.url, 1, queue(reqs)))
    return {
        "stub_delay_ms": delay * 1000,
        **s,
        "overhead_p50_ms": round(s["p50_ms"] - delay * 1000, 1),
    }


REDIS_URL = "redis://127.0.0.1:6379/15"  # a scratch db, flushed before each run


def _flush_redis() -> None:
    import redis

    redis.Redis.from_url(REDIS_URL).flushdb()


async def exp_redis(n: int = 160, duration_s: float = 20.0) -> dict[str, Any]:
    """Two Gateway replicas behind a round-robin balancer, with cache and limits in each
    process's memory vs in one shared Redis. Needs ``redis-server`` on localhost:6379.

    - cache: skewed repeat traffic (exact repeats, so no embedder quality is involved)
    - limits: one greedy client spread over both replicas; how many requests get through
    - overhead: latency of a cache miss and a hit with each store (stub waits 50 ms)
    """
    items = golden()
    out: dict[str, Any] = {}
    exact = CacheSettings(enabled=True, threshold=1.01)
    rng = random.Random(6)
    weights = [1 / (i + 1) for i in range(len(items))]
    texts = [rng.choices(items, weights)[0]["question"] for _ in range(n)]
    fast = {"cheap": {"latency_s": 0.05}, "frontier": {"latency_s": 0.05}}

    for store in ("memory", "redis"):
        url = REDIS_URL if store == "redis" else None
        if url:
            _flush_redis()
        cfg = make_config(cache=exact, redis_url=url)
        async with Server(cfg, fast, 8191, bge=False) as a, Server(cfg, fast, 8192, bge=False) as b:
            rs: list[Result] = []
            async with httpx.AsyncClient(timeout=60) as http:
                t0 = time.perf_counter()
                for i, text in enumerate(texts):
                    http.base_url = httpx.URL((a, b)[i % 2].url)
                    rs.append(await send(http, Req("load", "copilot-answer", text), t0))
        row = summarize(rs)
        hit = [r.latency_s * 1000 for r in rs if r.cache and r.cache.startswith("hit")]
        miss = [r.latency_s * 1000 for r in rs if r.cache == "miss"]
        row["hit_p50_ms"], row["miss_p50_ms"] = round(pct(hit, 0.5), 1), round(pct(miss, 0.5), 1)
        out[f"cache, 2 replicas / {store}"] = row

    limits = LimitSettings(enabled=True, tokens_per_minute=30_000, burst_tokens=5_000)
    for label, replicas, store in (("1 replica", 1, "memory"), ("2 replicas", 2, "memory"),
                                   ("2 replicas", 2, "redis")):  # fmt: skip
        url = REDIS_URL if store == "redis" else None
        if url:
            _flush_redis()
        cfg = make_config(limits=limits, redis_url=url)
        servers = [Server(cfg, fast, 8191 + i, bge=False) for i in range(replicas)]
        for srv in servers:
            await srv.__aenter__()
        try:
            rs = await _spread_load([srv.url for srv in servers], duration_s, rng, items)
        finally:
            for srv in servers:
                await srv.__aexit__()
        ok = [r for r in rs if r.status == 200]
        out[f"limits, {label} / {store}"] = {
            "configured_tokens_per_minute": limits.tokens_per_minute,
            "requests": len(rs),
            "admitted": len(ok),
            "admitted_per_minute": round(len(ok) / duration_s * 60, 1),
            "rate_limited_429": sum(r.status == 429 for r in rs),
        }
    return out


async def _spread_load(
    urls: list[str], duration_s: float, rng: random.Random, items: list[dict[str, Any]]
) -> list[Result]:
    """8 greedy workers, each request to the next replica in turn (a round-robin balancer)."""
    rs: list[Result] = []
    clients = [httpx.AsyncClient(base_url=u, timeout=60) for u in urls]
    t0 = time.perf_counter()

    async def greedy(w: int) -> None:
        k = w
        while time.perf_counter() - t0 < duration_s:
            q = rng.choice(items)["question"]
            rs.append(await send(clients[k % len(clients)], Req("greedy", "copilot-answer", q), t0))
            k += 1
            await asyncio.sleep(0.02)

    await asyncio.gather(*(greedy(w) for w in range(8)))
    for c in clients:
        await c.aclose()
    return rs


async def exp_stream(n: int = 100) -> dict[str, Any]:
    """Time to first token through the Gateway vs the stub's own (``latency_s`` = 200 ms to the
    first word, then 20 ms per word), with 8 concurrent streaming clients."""
    items = golden()
    rng = random.Random(7)
    ttft_stub = 0.2
    params = {
        name: {"latency_s": ttft_stub, "token_delay_s": 0.02, "output_tokens": 60}
        for name in ("cheap", "frontier")
    }
    out: dict[str, Any] = {}
    async with Server(make_config(), params) as srv:
        reqs = [rng.choice(items)["question"] for _ in range(n)]
        rows = await stream_load(srv.url, "copilot-answer", reqs, workers=8)
    out["stub-stream"] = {"stub_ttft_ms": ttft_stub * 1000, **summarize_stream(rows)}
    out["stub-stream"]["ttft_overhead_p50_ms"] = round(
        out["stub-stream"]["ttft_p50_ms"] - ttft_stub * 1000, 1
    )
    return out


@dataclass
class StreamResult:
    t: float
    status: int
    ttft_s: float | None
    total_s: float
    output_tokens: int
    error: str | None = None
    backend: str | None = None


async def stream_once(
    http: httpx.AsyncClient, model: str, text: str, t0: float, max_tokens: int = 256
) -> StreamResult:
    start = time.perf_counter()
    ttft = None
    out_tokens = 0
    error = backend = None
    body = {"model": model, "stream": True, "max_tokens": max_tokens,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": text}]}  # fmt: skip
    try:
        async with http.stream("POST", "/v1/chat/completions", json=body) as r:
            status = r.status_code
            if status == 200:
                async for line in r.aiter_lines():
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    ev = json.loads(line[6:])
                    if "error" in ev:
                        error = ev["error"]["type"]
                    elif ev["choices"] and ev["choices"][0]["delta"].get("content"):
                        ttft = ttft if ttft is not None else time.perf_counter() - start
                    if ev.get("usage"):
                        out_tokens = ev["usage"]["completion_tokens"]
                        backend = ev.get("pagerless", {}).get("backend", "direct")
            else:
                await r.aread()
    except httpx.HTTPError as e:
        status, error = 599, type(e).__name__
    return StreamResult(start - t0, status, ttft, time.perf_counter() - start, out_tokens,
                        error, backend)  # fmt: skip


async def stream_load(
    url: str, model: str, texts: list[str], workers: int, max_tokens: int = 256
) -> list[StreamResult]:
    it = iter(texts)
    rows: list[StreamResult] = []
    limits = httpx.Limits(max_connections=workers + 4)
    async with httpx.AsyncClient(base_url=url, timeout=300, limits=limits) as http:
        t0 = time.perf_counter()

        async def worker() -> None:
            while (text := next(it, None)) is not None:
                rows.append(await stream_once(http, model, text, t0, max_tokens))

        await asyncio.gather(*(worker() for _ in range(workers)))
    return rows


def summarize_stream(rows: list[StreamResult]) -> dict[str, Any]:
    ok = [r for r in rows if r.status == 200 and r.error is None and r.ttft_s is not None]
    wall = max((r.t + r.total_s for r in rows), default=0.0) - min((r.t for r in rows), default=0)
    ttft = [r.ttft_s * 1000 for r in ok if r.ttft_s is not None]
    total = [r.total_s * 1000 for r in ok]
    tokens = sum(r.output_tokens for r in ok)
    return {
        "requests": len(rows),
        "ok": len(ok),
        "error_rate": round(1 - len(ok) / max(len(rows), 1), 3),
        "errors": dict(Counter(r.error or f"HTTP {r.status}" for r in rows if r not in ok)),
        "ttft_p50_ms": round(pct(ttft, 0.5), 1),
        "ttft_p95_ms": round(pct(ttft, 0.95), 1),
        "latency_p50_ms": round(pct(total, 0.5), 1),
        "latency_p99_ms": round(pct(total, 0.99), 1),
        "output_tokens_per_s": round(tokens / wall, 1) if wall else None,
        "requests_per_s": round(len(ok) / wall, 2) if wall else None,
        "by_backend": {b: sum(r.backend == b for r in ok) for b in sorted({str(r.backend)
                                                                           for r in ok})},
    }  # fmt: skip


# --- vLLM on a rented GPU ----------------------------------------------------------------------

VLLM_MODEL = "Qwen/Qwen2.5-1.5B-Instruct"


def vllm_config(vllm_url: str, *, cache: bool = False) -> GatewayConfig:
    """The real default config plus a ``vllm`` backend. ``local`` = vLLM, falling back to
    Gemini Flash-Lite. vLLM's price is unknown up front (it is GPU-hours, not tokens), so it
    is left out and computed from the pod's hourly price after the run."""
    from pagerless_gateway.config import default_config

    base = default_config()
    # Paid-tier Gemini quota, so the fallback can absorb vLLM's traffic in the outage test.
    base = base.model_copy(update={"backends": [
        b.model_copy(update={"rpm": 1000}) for b in base.backends]})  # fmt: skip
    vllm = BackendSpec(name="vllm", kind="openai-compat", model_id=VLLM_MODEL,
                       base_url=vllm_url, timeout_s=120)  # fmt: skip
    routes = {**base.routes, "local": ["vllm", "gemini-flash-lite"], "local-only": ["vllm"]}
    return base.model_copy(
        update={
            "backends": [*base.backends, vllm],
            "routes": routes,
            "cache": CacheSettings(enabled=cache),
            "limits": LimitSettings(enabled=False),  # measure the backend, not our limiter
            "breaker": BreakerSettings(failure_threshold=5, cooldown_s=5),
        }
    )


def _questions(n: int, seed: int, skew: bool = False) -> list[str]:
    items = golden()
    rng = random.Random(seed)
    weights = [1 / (i + 1) if skew else 1.0 for i in range(len(items))]
    return [rng.choices(items, weights)[0]["question"] for _ in range(n)]


async def exp_vllm_sweep(
    vllm_url: str, levels: tuple[int, ...] = (1, 4, 16, 32, 64, 128, 256)
) -> dict[str, Any]:
    """Saturation: streaming requests through the Gateway at rising concurrency, plus rows
    straight to vLLM at 16 to 256 to show what the Gateway adds on a real model."""
    out: dict[str, Any] = {}
    async with Server(vllm_config(vllm_url), {}, 8193) as srv:
        for c in levels:
            texts = _questions(max(24, 4 * c), seed=c)
            out[f"gateway, {c} concurrent"] = summarize_stream(
                await stream_load(srv.url, "local-only", texts, workers=c)
            )
    direct = vllm_url.removesuffix("/v1")
    for c in (16, 64, 128, 256):
        rows = await stream_load(direct, VLLM_MODEL, _questions(4 * c, seed=c), workers=c)
        out[f"direct to vLLM, {c} concurrent"] = summarize_stream(rows)
    return out


async def exp_vllm_cache(vllm_url: str, n: int = 160) -> dict[str, Any]:
    """Skewed repeat traffic on the real model, semantic cache off vs on (bge-small)."""
    out: dict[str, Any] = {}
    texts = _questions(n, seed=8, skew=True)
    for label, on in (("cache off", False), ("cache on", True)):
        async with Server(vllm_config(vllm_url, cache=on), {}, 8193) as srv:
            rows = await stream_load(srv.url, "local-only", texts, workers=4)
            async with httpx.AsyncClient(base_url=srv.url) as http:
                counters = (await http.get("/stats")).json()["counters"]
        out[label] = {**summarize_stream(rows), "cache_hits": counters["cache_hits"],
                      "backend_calls": counters["by_backend"].get("vllm", 0)}  # fmt: skip
    return out


async def exp_vllm_failover(
    vllm_url: str, kill: Callable[[], Awaitable[None]], duration_s: float = 60.0, at: float = 20.0
) -> dict[str, Any]:
    """Outage: at ``at`` seconds the path to vLLM is cut (``kill``) while 8 clients stream
    through ``local`` (vLLM, then real Gemini Flash-Lite as the fallback)."""
    texts = iter(_questions(10_000, seed=9))
    rows: list[StreamResult] = []
    srv = Server(vllm_config(vllm_url), {}, 8193)
    async with srv, httpx.AsyncClient(base_url=srv.url, timeout=300) as http:
        t0 = time.perf_counter()

        async def worker() -> None:
            while time.perf_counter() - t0 < duration_s:
                r = await stream_once(http, "local", next(texts), t0)
                rows.append(r)
                if r.status != 200 or r.error:
                    await asyncio.sleep(1.0)  # a client backs off after an error

        async def killer() -> None:
            await asyncio.sleep(at)
            await kill()

        await asyncio.gather(*(worker() for _ in range(8)), killer())
        counters = (await http.get("/stats")).json()["counters"]
    before = [r for r in rows if r.t < at]
    after = [r for r in rows if r.t >= at]
    fallback_ok = [r for r in after if r.status == 200 and r.error is None
                   and r.backend == "gemini-flash-lite"]  # fmt: skip
    return {
        "before_kill": summarize_stream(before),
        "after_kill": summarize_stream(after),
        "first_fallback_success_s": round(min(r.t + r.total_s for r in fallback_ok) - at, 2)
        if fallback_ok
        else None,
        "counters": counters,
    }


def _relay(port: int, upstream: str) -> None:  # pragma: no cover - child process
    """A plain HTTP pass-through to vLLM. Killing this process is how the failover test takes
    the backend away: the Gateway then sees refused connections, as from a crashed server."""
    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    app = FastAPI()
    http = httpx.AsyncClient(timeout=300)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/{path:path}")
    async def forward(path: str, request: Request) -> StreamingResponse:
        req = http.build_request("POST", f"{upstream}/{path}", content=await request.body(),
                                 headers={"content-type": "application/json"})  # fmt: skip
        r = await http.send(req, stream=True)
        return StreamingResponse(r.aiter_raw(), status_code=r.status_code,
                                 media_type=r.headers.get("content-type"))  # fmt: skip

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


class Relay(Server):
    def __init__(self, upstream: str, port: int = 8194) -> None:
        self.url = f"http://127.0.0.1:{port}"
        self._proc = mp.get_context("spawn").Process(target=_relay, args=(port, upstream))


async def exp_vllm(vllm_url: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "sweep": await exp_vllm_sweep(vllm_url),
        "cache": await exp_vllm_cache(vllm_url),
    }
    relay = Relay(vllm_url)
    async with relay:

        async def kill() -> None:
            await relay.__aexit__()

        out["failover"] = await exp_vllm_failover(relay.url + "/v1", kill)
    return out


SEMANTIC_THRESHOLD = 0.92  # set from `calibrate`; see README


def calibrate() -> dict[str, Any]:
    """Threshold sweep with the real embedder: how many paraphrases hit vs how many near-miss
    questions hit wrongly, with all 80 originals cached."""
    from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder
    from pagerless_core import Completion

    ps = probes()
    embedder = SentenceTransformerEmbedder()
    cache = SemanticCache(embedder, threshold=0.0, max_entries=1000)
    for p in ps:
        c = Completion(text=p["id"], model="m", input_tokens=1, output_tokens=1, latency_ms=0)
        cache.put("s", p["question"], c)
    rows = []
    for t in (0.80, 0.84, 0.86, 0.88, 0.90, 0.92, 0.94, 0.96, 0.98):
        cache.threshold = t
        hit_ok = hit_wrong = false_hit = 0
        for p in ps:
            h = cache.get("s", p["paraphrase"])
            if h is not None:
                hit_ok += h.completion.text == p["id"]
                hit_wrong += h.completion.text != p["id"]
            false_hit += cache.get("s", p["near_miss"]) is not None
        rows.append(
            {
                "threshold": t,
                "paraphrase_hit_rate": round(hit_ok / len(ps), 3),
                "paraphrase_wrong_source": hit_wrong,
                "near_miss_false_hit_rate": round(false_hit / len(ps), 3),
            }
        )
    # Latency of one embedding on this machine (cache lookup cost on a miss).
    t0 = time.perf_counter()
    for p in ps[:40]:
        embedder.embed_query(p["question"])
    return {
        "n": len(ps),
        "sweep": rows,
        "embed_ms_per_query": round((time.perf_counter() - t0) / 40 * 1000, 1),
    }


async def smoke() -> dict[str, Any]:
    """A handful of real calls through the real default config (needs GEMINI_API_KEY), to check
    the Gateway works against a live provider and to read real latency. Free-tier daily quotas
    (about 20 requests per model per day) are why this is not a load test."""
    from pagerless_gateway.config import default_config

    cfg = default_config()
    ps = probes()[:2]
    asks = [
        ("first call", ps[0]["question"]),
        ("exact repeat", ps[0]["question"]),
        ("paraphrase", ps[0]["paraphrase"]),
        ("different question", ps[1]["question"]),
    ]
    rows = []
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gw", timeout=120
        ) as http:
            for label, text in asks:
                t0 = time.perf_counter()
                r = await http.post(
                    "/v1/chat/completions",
                    json={"model": "copilot-answer", "max_tokens": 1500,
                          "messages": [{"role": "user", "content": text}]},
                )  # fmt: skip
                ms = (time.perf_counter() - t0) * 1000
                meta = r.json().get("pagerless", {}) if r.status_code == 200 else {}
                rows.append(
                    {"call": label, "status": r.status_code, "latency_ms": round(ms, 1),
                     "cache": meta.get("cache"), "backend": meta.get("backend"),
                     "cost_usd": meta.get("cost_usd")}
                )  # fmt: skip
    return {"calls": rows}


EXPERIMENTS: dict[str, Callable[[], Coroutine[Any, Any, dict[str, Any]]]] = {
    "routing": exp_routing,
    "cache": exp_cache,
    "limits": exp_limits,
    "fallback": exp_fallback,
    "overhead": exp_overhead,
    "redis": exp_redis,
    "stream": exp_stream,
    "smoke": smoke,
}


def main() -> None:
    global CHEAP_LATENCY_S, FRONTIER_LATENCY_S
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("what", choices=["calibrate", "all", "vllm", *EXPERIMENTS])
    ap.add_argument(
        "--vllm-url", help="vllm: OpenAI base URL, e.g. https://<pod>-8000.proxy.runpod.net/v1"
    )
    ap.add_argument(
        "--pod-id", help="vllm: RunPod pod to stop mid-run for the failover test (last)"
    )
    ap.add_argument("--cheap-latency", type=float, default=CHEAP_LATENCY_S, help="stub seconds")
    ap.add_argument(
        "--frontier-latency", type=float, default=FRONTIER_LATENCY_S, help="stub seconds"
    )
    args = ap.parse_args()
    CHEAP_LATENCY_S, FRONTIER_LATENCY_S = args.cheap_latency, args.frontier_latency
    RESULTS.mkdir(exist_ok=True)
    names = (
        ["calibrate", *(e for e in EXPERIMENTS if e != "smoke")]
        if args.what == "all"
        else [args.what]
    )
    for name in names:
        t0 = time.perf_counter()
        if name == "calibrate":
            result = calibrate()
        elif name == "vllm":
            result = asyncio.run(exp_vllm(args.vllm_url))
        else:
            result = asyncio.run(EXPERIMENTS[name]())
        result["_meta"] = {
            "stub_cheap_latency_s": CHEAP_LATENCY_S,
            "stub_frontier_latency_s": FRONTIER_LATENCY_S,
            "wall_s": round(time.perf_counter() - t0, 1),
        }
        (RESULTS / f"{name}.json").write_text(json.dumps(result, indent=1) + "\n")
        print(f"== {name} ({result['_meta']['wall_s']} s)")
        print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
