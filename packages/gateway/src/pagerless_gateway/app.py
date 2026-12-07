"""FastAPI app: an OpenAI-compatible ``/v1/chat/completions`` in front of the Gateway.

Client identity for rate limits comes from the ``x-client-id`` header (default
``anonymous``). Trace context arrives as a W3C ``traceparent`` header, so the Gateway's spans
join the caller's trace.

``stream: true`` returns OpenAI-style server-sent events. Rate-limit and budget errors still
come back as plain HTTP errors (they are checked before the stream starts); a backend failure
after that arrives as an ``error`` event, since the 200 status has already been sent.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import ChatMessage, Role
from pagerless_core.model_client import ModelRefusedError
from pagerless_core.tracing import continue_trace, setup_telemetry, shutdown_telemetry
from pagerless_gateway.backends import Backend, build_backend
from pagerless_gateway.cache import Cache, QueryEmbedder, RedisSemanticCache, SemanticCache
from pagerless_gateway.config import GatewayConfig, load_config
from pagerless_gateway.errors import (
    AllBackendsFailedError,
    BackendError,
    OverBudgetError,
    RateLimitedError,
)
from pagerless_gateway.limiter import Buckets, RedisBuckets
from pagerless_gateway.service import Gateway, GatewayResult


class RecycleConnections:
    """ASGI middleware: answer about one request in ``every`` with ``Connection: close``.

    Random rather than counted per connection, so it keeps no state. The client reconnects
    on its next request and kube-proxy may pick another pod, so new replicas start taking
    load within seconds (without it, the first Kubernetes load test kept all traffic on the
    first pod after the HPA added two more)."""

    def __init__(self, app: Any, every: int, rng: random.Random | None = None) -> None:
        self.app, self.every, self.rng = app, every, rng or random.Random()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or self.rng.random() >= 1 / self.every:
            await self.app(scope, receive, send)
            return

        async def closing_send(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = [h for h in message.get("headers", []) if h[0].lower() != b"connection"]
                message = {**message, "headers": [*headers, (b"connection", b"close")]}
            await send(message)

        await self.app(scope, receive, closing_send)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    max_tokens: int = Field(default=1024, ge=1)
    temperature: float = Field(default=0.0, ge=0)
    stream: bool = False


def _error(
    status: int, kind: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = {"error": {"type": kind, "message": message}}
    return JSONResponse(body, status_code=status, headers=headers)


def create_app(
    config: GatewayConfig | None = None,
    backends: Mapping[str, Backend] | None = None,
    embedder: QueryEmbedder | None = None,
) -> FastAPI:
    """Build the app. Tests and the load test pass fakes; ``__main__`` passes nothing and gets
    real backends and the bge-small embedder from the environment."""
    cfg = config or load_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_telemetry("pagerless-gateway")
        used = (
            backends if backends is not None else {b.name: build_backend(b) for b in cfg.backends}
        )
        cache: Cache | None = None
        buckets: Buckets | None = None
        sync_redis = async_redis = None
        if cfg.redis_url:
            import redis
            import redis.asyncio

            sync_redis = redis.Redis.from_url(cfg.redis_url)
            async_redis = redis.asyncio.Redis.from_url(cfg.redis_url)
            buckets = RedisBuckets(async_redis)
        if cfg.cache.enabled:
            emb = embedder or _default_embedder()
            c = cfg.cache
            cache = (
                RedisSemanticCache(
                    sync_redis, emb, threshold=c.threshold, ttl_s=c.ttl_s, max_entries=c.max_entries
                )
                if sync_redis is not None
                else SemanticCache(
                    emb, threshold=c.threshold, ttl_s=c.ttl_s, max_entries=c.max_entries
                )
            )
        app.state.gateway = Gateway(cfg, used, cache, buckets=buckets)
        yield
        if sync_redis is not None and async_redis is not None:
            sync_redis.close()
            await async_redis.aclose()
        shutdown_telemetry()

    app = FastAPI(title="Pagerless Gateway", lifespan=lifespan)
    if cfg.max_requests_per_connection:
        app.add_middleware(RecycleConnections, every=cfg.max_requests_per_connection)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        names = ["auto", *cfg.routes]
        return {"object": "list", "data": [{"id": n, "object": "model"} for n in names]}

    @app.get("/stats")
    async def stats(request: Request) -> dict[str, Any]:
        gw: Gateway = request.app.state.gateway
        return {"counters": vars(gw.counters), "breakers": gw.breaker_states()}

    @app.post("/v1/chat/completions", response_model=None)
    async def chat(
        body: ChatRequest,
        request: Request,
        x_client_id: Annotated[str, Header()] = "anonymous",
    ) -> Any:
        gw: Gateway = request.app.state.gateway
        if body.model != "auto" and body.model not in cfg.routes:
            return _error(404, "model_not_found", f"unknown model {body.model!r}")
        if body.stream:
            return await _stream(gw, body, dict(request.headers), x_client_id)
        with continue_trace(dict(request.headers)):
            try:
                r = await gw.complete(
                    body.messages,
                    model=body.model,
                    client=x_client_id,
                    max_tokens=body.max_tokens,
                    temperature=body.temperature,
                )
            except RateLimitedError as e:
                retry = max(1, int(e.retry_after_s) + 1)
                return _error(429, "rate_limited", str(e), {"retry-after": str(retry)})
            except OverBudgetError as e:
                return _error(400, "over_budget", str(e))
            except ModelRefusedError as e:
                return _error(422, "refused", str(e))
            except AllBackendsFailedError as e:
                return _error(502, "all_backends_failed", str(e))
        c = r.completion
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": c.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": Role.ASSISTANT.value, "content": c.text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": c.input_tokens,
                "completion_tokens": c.output_tokens,
                "total_tokens": c.input_tokens + c.output_tokens,
            },
            "pagerless": {
                "logical_model": r.logical_model,
                "backend": r.backend,
                "route": r.route_decision,
                "cache": r.cache,
                "cost_usd": c.cost_usd,
                "fallbacks": r.fallbacks,
            },
        }

    return app


def _pagerless_block(r: GatewayResult) -> dict[str, Any]:
    return {
        "logical_model": r.logical_model,
        "backend": r.backend,
        "route": r.route_decision,
        "cache": r.cache,
        "cost_usd": r.completion.cost_usd,
        "fallbacks": r.fallbacks,
    }


async def _stream(
    gw: Gateway, body: ChatRequest, headers: dict[str, str], client: str
) -> JSONResponse | StreamingResponse:
    try:
        adm = await gw.admit(body.messages, model=body.model, client=client,
                             max_tokens=body.max_tokens)  # fmt: skip
    except RateLimitedError as e:
        retry = max(1, int(e.retry_after_s) + 1)
        return _error(429, "rate_limited", str(e), {"retry-after": str(retry)})
    except OverBudgetError as e:
        return _error(400, "over_budget", str(e))

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    def chunk(delta: dict[str, str], finish: str | None = None, **extra: Any) -> str:
        data = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": body.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            **extra,
        }
        return f"data: {json.dumps(data)}\n\n"

    async def events() -> AsyncIterator[str]:
        # The response body runs after the handler returns, so the caller's trace context is
        # attached here, in the task that drives the stream.
        with continue_trace(headers):
            first = True
            try:
                async for ev in gw.stream(
                    adm, body.messages, max_tokens=body.max_tokens, temperature=body.temperature
                ):
                    if isinstance(ev, str):
                        delta = {"role": Role.ASSISTANT.value, "content": ev} if first else {
                            "content": ev}  # fmt: skip
                        first = False
                        yield chunk(delta)
                        continue
                    c = ev.completion
                    usage = {
                        "prompt_tokens": c.input_tokens,
                        "completion_tokens": c.output_tokens,
                        "total_tokens": c.input_tokens + c.output_tokens,
                    }
                    yield chunk({}, "stop", usage=usage, pagerless=_pagerless_block(ev))
            except ModelRefusedError as e:
                yield _sse_error("refused", str(e))
            except AllBackendsFailedError as e:
                yield _sse_error("all_backends_failed", str(e))
            except BackendError as e:
                yield _sse_error("backend_failed", str(e))
            yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


def _sse_error(kind: str, message: str) -> str:
    return f"data: {json.dumps({'error': {'type': kind, 'message': message}})}\n\n"


def _default_embedder() -> QueryEmbedder:
    """bge-small through Copilot's embedder (needs the ``models`` extra: torch)."""
    from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder

    return SentenceTransformerEmbedder()
