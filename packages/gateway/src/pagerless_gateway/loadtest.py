"""Load tests and calibration for the Gateway, against stub backends (no free-tier quota).

    uv run python -m pagerless_gateway.loadtest calibrate     # cache threshold sweep (bge-small)
    uv run python -m pagerless_gateway.loadtest routing       # cheap vs frontier routing
    uv run python -m pagerless_gateway.loadtest cache         # cache off / exact / semantic
    uv run python -m pagerless_gateway.loadtest limits        # greedy client vs polite client
    uv run python -m pagerless_gateway.loadtest fallback      # a backend dies mid-run
    uv run python -m pagerless_gateway.loadtest overhead      # what the Gateway itself adds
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
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import Request

from pagerless_gateway.app import create_app
from pagerless_gateway.backends import Backend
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
    )
    cfg.validate_routes()
    return cfg


# --- Server process ---------------------------------------------------------------------------


def _serve(
    port: int, cfg_json: str, stub_params: dict[str, dict[str, Any]], bge: bool
) -> None:  # pragma: no cover - runs in a child process
    import uvicorn

    cfg = GatewayConfig.model_validate_json(cfg_json)
    stub_map = {b.name: StubBackend(b, **stub_params.get(b.name, {})) for b in cfg.backends}
    backends: dict[str, Backend] = dict(stub_map)
    embedder = None
    if cfg.cache.enabled:
        from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder

        embedder = SentenceTransformerEmbedder()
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
        self, cfg: GatewayConfig, stub_params: dict[str, dict[str, Any]], port: int = 8191
    ) -> None:
        self.url = f"http://127.0.0.1:{port}"
        ctx = mp.get_context("spawn")
        self._proc = ctx.Process(
            target=_serve, args=(port, cfg.model_dump_json(), stub_params, cfg.cache.enabled)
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
    "smoke": smoke,
}


def main() -> None:
    global CHEAP_LATENCY_S, FRONTIER_LATENCY_S
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("what", choices=["calibrate", "all", *EXPERIMENTS])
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
        result = calibrate() if name == "calibrate" else asyncio.run(EXPERIMENTS[name]())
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
