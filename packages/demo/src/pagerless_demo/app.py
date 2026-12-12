"""A fake checkout API that Prometheus scrapes and that faults can be injected into.

It generates its own traffic so metrics move without a load generator. Three faults:

- ``latency``: every request sleeps an extra ``ms`` (default 800 ms).
- ``pool``: a stuck batch job holds every database connection, so requests wait for a
  connection, time out and fail with 503.
- ``bad-config``: a "deploy" ships config v2 with a payment timeout of 10 ms, so most
  payment calls time out and fail with 502. It is recorded in ``/admin/deploys``.

The ``/admin`` GET endpoints are the demo's stand-in for the systems Triage reads in real
life (a log store, a deploy history, the pod API). The ``/admin`` POST endpoints are the
mutations an approved action may make (set config, restart, scale, deploy freeze, end the
stuck transaction, page a human). Each takes an ``Idempotency-Key`` header
(idempotency.py) and is written to ``GET /admin/effects``, a ledger of changes that really
happened, which the chaos test reads to count duplicates. Faults, logs and keys are in
memory; restarting the process clears them.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

from pagerless_demo.idempotency import (
    IdempotencyStore,
    KeyInFlightError,
    KeyReusedError,
    fingerprint,
)

SERVICE = "checkout"
POD = "checkout-7d9f8b6c5-x2x4p"

Fault = Literal["latency", "pool", "bad-config"]
FAULTS: tuple[Fault, ...] = ("latency", "pool", "bad-config")

GOOD_CONFIG: dict[str, int | str] = {"version": "v1", "payment_timeout_ms": 2000}
BAD_CONFIG: dict[str, int | str] = {"version": "v2", "payment_timeout_ms": 10}
CONFIGS = {"v1": GOOD_CONFIG, "v2": BAD_CONFIG}
MAX_REPLICAS = 10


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
    replicas: int = 1
    deploy_freeze: bool = False


class Effect(BaseModel):
    """One change that was really applied (a replayed request adds nothing)."""

    seq: int
    ts: float
    kind: str
    detail: dict[str, Any]
    idempotency_key: str | None
    run: str | None
    """``X-Pagerless-Run`` header: which action run sent it (for the chaos test's count)."""
    step: str | None
    """``X-Pagerless-Step`` header: which step of that run."""


class ConfigChange(BaseModel):
    version: str
    reason: str = Field(default="", max_length=300)


class ScaleChange(BaseModel):
    replicas: int = Field(ge=1, le=MAX_REPLICAS)


class FreezeChange(BaseModel):
    frozen: bool


class PageRequest(BaseModel):
    summary: str = Field(min_length=1, max_length=500)
    severity: Literal["critical", "high", "medium", "low"] = "high"


@dataclass
class Settings:
    pool_size: int = 10
    pool_wait_s: float = 0.5
    traffic_rps: float = 5.0
    seed: int = 7
    log_capacity: int = 2000
    stdout_logs: bool = False
    """Also print each log line as ``LEVEL message`` (``serve`` turns it on)."""
    admin_delay_s: float = 0.0
    """Time each mutation takes before it applies: widens the window a crash can hit."""
    admin_fail_rate: float = 0.0
    """Share of mutations that answer 503 (fault injection for retries)."""
    admin_fail_mode: Literal["before", "after"] = "after"
    """``after``: the change is applied and then the answer is lost (the worst case)."""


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
    fault_rng: random.Random = field(default_factory=random.Random)
    restarts: int = 0
    replicas: int = 1
    deploy_freeze: bool = False
    pages: list[PageRequest] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)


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
    state = _State(
        settings=settings,
        rng=random.Random(settings.seed),
        fault_rng=random.Random(settings.seed + 1),
    )
    idem = IdempotencyStore()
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
        if fault == "bad-config" and state.deploy_freeze:
            raise HTTPException(423, "deploys are frozen")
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
            restarts=state.restarts,
            uptime_s=time.time() - state.started,
            config_version=str(state.config["version"]),
            db_pool_in_use=p.in_use,
            db_pool_size=p.size,
            replicas=state.replicas,
            deploy_freeze=state.deploy_freeze,
        )

    # Mutations ----------------------------------------------------------------------------

    async def mutate(
        request: Request,
        body: BaseModel | None,
        kind: str,
        change: Callable[[], dict[str, Any]],
    ) -> JSONResponse:
        key = request.headers.get("idempotency-key") or None
        data = body.model_dump(mode="json") if body is not None else None
        fp = fingerprint(request.method, request.url.path, data)
        injected = settings.admin_fail_rate > 0 and (
            state.fault_rng.random() < settings.admin_fail_rate
        )
        if injected and settings.admin_fail_mode == "before":
            return JSONResponse({"error": "injected failure before apply"}, status_code=503)

        async def apply() -> tuple[int, dict[str, Any]]:
            if settings.admin_delay_s:
                await asyncio.sleep(settings.admin_delay_s)
            detail = change()  # may raise HTTPException: nothing applied, key forgotten
            state.effects.append(
                Effect(
                    seq=len(state.effects) + 1,
                    ts=time.time(),
                    kind=kind,
                    detail=detail,
                    idempotency_key=key,
                    run=request.headers.get("x-pagerless-run"),
                    step=request.headers.get("x-pagerless-step"),
                )
            )
            return 200, {"applied": kind, **detail}

        try:
            status, out, replayed = await idem.run(key, fp, apply)
        except KeyReusedError:
            return JSONResponse(
                {"error": "Idempotency-Key reused with a different request"}, status_code=422
            )
        except KeyInFlightError:
            return JSONResponse({"error": "a request with this key is running"}, status_code=409)
        if injected and not replayed:  # applied, then the answer is "lost"
            return JSONResponse({"error": "injected failure after apply"}, status_code=503)
        headers = {"Idempotent-Replayed": "true" if replayed else "false"}
        return JSONResponse(out, status_code=status, headers=headers)

    @app.post("/admin/config")
    async def set_config(change: ConfigChange, request: Request) -> JSONResponse:
        def do() -> dict[str, Any]:
            if change.version not in CONFIGS:
                raise HTTPException(404, f"unknown config version {change.version!r}")
            before = str(state.config["version"])
            state.config = dict(CONFIGS[change.version])
            why = change.reason or f"config set to {change.version}"
            d = record_deploy(change.version, why)
            return {"from_version": before, "to_version": change.version, "deploy": d.id}

        return await mutate(request, change, "set_config", do)

    @app.post("/admin/restart")
    async def restart(request: Request) -> JSONResponse:
        def do() -> dict[str, Any]:
            # A restart drops the process's connections, so a stuck transaction ends too.
            if state.pool_holder:
                state.pool_holder.cancel()
                state.pool_holder = None
            state.restarts += 1
            state.started = time.time()
            log("WARN", f"pod {POD} restarted (restart #{state.restarts})")
            return {"restarts": state.restarts}

        return await mutate(request, None, "restart", do)

    @app.post("/admin/scale")
    async def scale(change: ScaleChange, request: Request) -> JSONResponse:
        def do() -> dict[str, Any]:
            before = state.replicas
            state.replicas = change.replicas
            log("INFO", f"scaled {SERVICE} from {before} to {change.replicas} replicas")
            return {"from_replicas": before, "to_replicas": change.replicas}

        return await mutate(request, change, "scale", do)

    @app.post("/admin/freeze")
    async def freeze(change: FreezeChange, request: Request) -> JSONResponse:
        def do() -> dict[str, Any]:
            before = state.deploy_freeze
            state.deploy_freeze = change.frozen
            log("INFO", f"deploy freeze {'on' if change.frozen else 'off'}")
            return {"from_frozen": before, "to_frozen": change.frozen}

        return await mutate(request, change, "freeze", do)

    @app.post("/admin/transactions/terminate")
    async def terminate(request: Request) -> JSONResponse:
        def do() -> dict[str, Any]:
            ended = state.pool_holder is not None and not state.pool_holder.done()
            if state.pool_holder:
                state.pool_holder.cancel()
                state.pool_holder = None
            if ended:
                log("WARN", "terminated long-running transaction from reconcile-orders")
            return {"terminated": ended}

        return await mutate(request, None, "terminate_transaction", do)

    @app.post("/admin/pages")
    async def page(req: PageRequest, request: Request) -> JSONResponse:
        def do() -> dict[str, Any]:
            state.pages.append(req)
            log("WARN", f"paged on-call ({req.severity}): {req.summary}")
            return {"page": len(state.pages)}

        return await mutate(request, req, "page", do)

    @app.get("/admin/effects")
    async def effects(run: str | None = None) -> list[Effect]:
        return [e for e in state.effects if run is None or e.run == run]

    return app
