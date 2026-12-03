"""A fake checkout API that Prometheus scrapes and that faults can be injected into.

It generates its own traffic so metrics move without a load generator. Three faults:

- ``latency``: every request sleeps an extra ``ms`` (default 800 ms).
- ``pool``: a stuck batch job holds every database connection, so requests wait for a
  connection, time out and fail with 503.
- ``bad-config``: a "deploy" ships config v2 with a payment timeout of 10 ms, so most
  payment calls time out and fail with 502. It is recorded in ``/admin/deploys``.

The ``/admin`` endpoints are the demo's stand-in for the systems Triage reads in real life
(a log store, a deploy history, the pod API). Faults and logs are in memory; a restart
clears them.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Literal

from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from pydantic import BaseModel

SERVICE = "checkout"
POD = "checkout-7d9f8b6c5-x2x4p"

Fault = Literal["latency", "pool", "bad-config"]
FAULTS: tuple[Fault, ...] = ("latency", "pool", "bad-config")

GOOD_CONFIG: dict[str, int | str] = {"version": "v1", "payment_timeout_ms": 2000}
BAD_CONFIG: dict[str, int | str] = {"version": "v2", "payment_timeout_ms": 10}


class LogLine(BaseModel):
    ts: float
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    message: str


class Deploy(BaseModel):
    id: str
    service: str
    version: str
    ts: float
    author: str
    description: str


class PodStatus(BaseModel):
    name: str
    service: str
    phase: Literal["Running"]
    ready: bool
    restarts: int
    uptime_s: float
    config_version: str
    db_pool_in_use: int
    db_pool_size: int


@dataclass
class Settings:
    pool_size: int = 10
    pool_wait_s: float = 0.5
    traffic_rps: float = 5.0
    seed: int = 7
    log_capacity: int = 2000
    stdout_logs: bool = False
    """Also print each log line as ``LEVEL message`` (``serve`` turns it on)."""


@dataclass
class _State:
    settings: Settings
    started: float = field(default_factory=time.time)
    extra_latency_ms: int = 0
    config: dict[str, int | str] = field(default_factory=lambda: dict(GOOD_CONFIG))
    pool_holder: asyncio.Task[None] | None = None
    deploys: list[Deploy] = field(default_factory=list)
    logs: deque[LogLine] = field(default_factory=deque)
    rng: random.Random = field(default_factory=random.Random)


class _Metrics:
    def __init__(self, registry: CollectorRegistry, pool_size: int) -> None:
        self.requests = Counter(
            "http_requests", "Requests served.", ["route", "status"], registry=registry
        )
        self.latency = Histogram(
            "http_request_duration_seconds",
            "Request latency.",
            ["route"],
            buckets=(0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            registry=registry,
        )
        self.pool_in_use = Gauge(
            "db_pool_connections_in_use", "Database connections checked out.", registry=registry
        )
        self.pool_size = Gauge("db_pool_size", "Database pool capacity.", registry=registry)
        self.pool_size.set(pool_size)
        self.pool_timeouts = Counter(
            "db_pool_acquire_timeouts",
            "Requests that gave up waiting for a connection.",
            registry=registry,
        )


class _Pool:
    """A counting semaphore that reports how many connections are checked out."""

    def __init__(self, size: int, metrics: _Metrics) -> None:
        self.size = size
        self._sem = asyncio.Semaphore(size)
        self._metrics = metrics
        self.in_use = 0

    async def acquire(self, timeout_s: float) -> bool:
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout_s)
        except TimeoutError:
            return False
        self.in_use += 1
        self._metrics.pool_in_use.set(self.in_use)
        return True

    def release(self) -> None:
        self.in_use -= 1
        self._metrics.pool_in_use.set(self.in_use)
        self._sem.release()


class CheckoutResult(BaseModel):
    status: int
    order_id: str | None = None
    error: str | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    registry = CollectorRegistry()
    metrics = _Metrics(registry, settings.pool_size)
    state = _State(settings=settings, rng=random.Random(settings.seed))
    state.logs = deque(maxlen=settings.log_capacity)
    pool: _Pool | None = None  # created inside the running event loop

    def log(level: Literal["DEBUG", "INFO", "WARN", "ERROR"], message: str) -> None:
        state.logs.append(LogLine(ts=time.time(), level=level, message=message))
        if settings.stdout_logs:  # so `kubectl logs` (and Triage on Kubernetes) see them too
            print(f"{level} {message}", flush=True)

    def get_pool() -> _Pool:
        nonlocal pool
        if pool is None:
            pool = _Pool(settings.pool_size, metrics)
        return pool

    async def checkout() -> CheckoutResult:
        t0 = time.perf_counter()
        result = await _checkout_inner()
        metrics.requests.labels(route="/checkout", status=str(result.status)).inc()
        metrics.latency.labels(route="/checkout").observe(time.perf_counter() - t0)
        return result

    async def _checkout_inner() -> CheckoutResult:
        p = get_pool()
        if not await p.acquire(settings.pool_wait_s):
            metrics.pool_timeouts.inc()
            msg = (
                f"could not acquire db connection within {int(settings.pool_wait_s * 1000)}ms: "
                f"pool exhausted ({p.in_use}/{p.size} in use)"
            )
            log("ERROR", f"POST /checkout 503 {msg}")
            return CheckoutResult(status=503, error=msg)
        try:
            await asyncio.sleep(state.rng.uniform(0.02, 0.06) + state.extra_latency_ms / 1000)
            payment_ms = state.rng.uniform(30, 120)
            timeout_ms = int(state.config["payment_timeout_ms"])
            if payment_ms > timeout_ms:
                msg = (
                    f"payment gateway timeout after {timeout_ms}ms "
                    f"(config {state.config['version']}: payment_timeout_ms={timeout_ms})"
                )
                log("ERROR", f"POST /checkout 502 {msg}")
                return CheckoutResult(status=502, error=msg)
            await asyncio.sleep(payment_ms / 1000)
            order_id = f"ord-{state.rng.randrange(16**8):08x}"
            if state.rng.random() < 0.05:
                log("INFO", f"POST /checkout 200 order={order_id}")
            return CheckoutResult(status=200, order_id=order_id)
        finally:
            p.release()

    async def traffic() -> None:
        if settings.traffic_rps <= 0:
            return
        tasks: set[asyncio.Task[CheckoutResult]] = set()
        while True:
            task = asyncio.create_task(checkout())
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            await asyncio.sleep(state.rng.expovariate(settings.traffic_rps))

    async def hold_pool() -> None:
        """The pool fault: a batch job that checks out every connection and never returns."""
        p = get_pool()
        held = 0
        try:
            for _ in range(p.size):
                if await p.acquire(timeout_s=30):
                    held += 1
            log("WARN", f"batch job reconcile-orders holding {held} db connections (txn open)")
            opened = time.time()
            while True:
                await asyncio.sleep(10)
                age = int(time.time() - opened)
                log(
                    "WARN",
                    f"long-running transaction from reconcile-orders, age {age}s, "
                    "state=idle in transaction",
                )
        finally:
            for _ in range(held):
                p.release()

    def record_deploy(version: str, description: str) -> Deploy:
        d = Deploy(
            id=f"deploy-{len(state.deploys) + 1:03d}",
            service=SERVICE,
            version=version,
            ts=time.time(),
            author="ci-bot",
            description=description,
        )
        state.deploys.append(d)
        log("INFO", f"config reloaded: version={version} ({description})")
        return d

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        get_pool()
        record_deploy("v1", "initial release")
        log("INFO", f"checkout started, db pool size {settings.pool_size}")
        task = asyncio.create_task(traffic())
        yield
        task.cancel()
        if state.pool_holder:
            state.pool_holder.cancel()

    app = FastAPI(title="checkout (Pagerless demo)", lifespan=lifespan)

    @app.post("/checkout")
    async def post_checkout(response: Response) -> CheckoutResult:
        result = await checkout()
        response.status_code = result.status
        return result

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        p = get_pool()
        if p.in_use >= p.size:
            raise HTTPException(503, "db pool exhausted")
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/admin/faults/{fault}")
    async def inject(fault: Fault, ms: int = 800) -> dict[str, str]:
        if fault == "latency":
            state.extra_latency_ms = ms
            log("WARN", f"upstream inventory-db responding slowly (+{ms}ms per query)")
        elif fault == "pool":
            if state.pool_holder is None or state.pool_holder.done():
                state.pool_holder = asyncio.create_task(hold_pool())
        else:
            state.config = dict(BAD_CONFIG)
            record_deploy("v2", "tune payment client: payment_timeout_ms 2000 -> 10")
        return {"injected": fault}

    @app.delete("/admin/faults")
    async def clear() -> dict[str, str]:
        state.extra_latency_ms = 0
        if state.pool_holder:
            state.pool_holder.cancel()
            state.pool_holder = None
        if state.config["version"] != GOOD_CONFIG["version"]:
            state.config = dict(GOOD_CONFIG)
            record_deploy("v1", "rollback to v1")
        return {"cleared": "all"}

    @app.get("/admin/logs")
    async def logs(
        q: str = "", level: str | None = None, since_s: float = 1800, limit: int = 100
    ) -> list[LogLine]:
        cutoff = time.time() - since_s
        hits = [
            line
            for line in state.logs
            if line.ts >= cutoff
            and (not q or q.lower() in line.message.lower())
            and (level is None or line.level == level.upper())
        ]
        return hits[-limit:]

    @app.get("/admin/deploys")
    async def deploys(since_s: float = 86400) -> list[Deploy]:
        cutoff = time.time() - since_s
        return [d for d in state.deploys if d.ts >= cutoff]

    @app.get("/admin/status")
    async def status() -> PodStatus:
        p = get_pool()
        return PodStatus(
            name=POD,
            service=SERVICE,
            phase="Running",
            ready=p.in_use < p.size,
            restarts=0,
            uptime_s=time.time() - state.started,
            config_version=str(state.config["version"]),
            db_pool_in_use=p.in_use,
            db_pool_size=p.size,
        )

    return app
