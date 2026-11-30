"""FastAPI app: an OpenAI-compatible ``/v1/chat/completions`` in front of the Gateway.

Client identity for rate limits comes from the ``x-client-id`` header (default
``anonymous``). Trace context arrives as a W3C ``traceparent`` header, so the Gateway's spans
join the caller's trace. Streaming is not implemented yet and is rejected with a 400.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import ChatMessage, Role
from pagerless_core.model_client import ModelRefusedError
from pagerless_core.tracing import continue_trace, setup_telemetry, shutdown_telemetry
from pagerless_gateway.backends import Backend, build_backend
from pagerless_gateway.cache import QueryEmbedder, SemanticCache
from pagerless_gateway.config import GatewayConfig, load_config
from pagerless_gateway.errors import AllBackendsFailedError, OverBudgetError, RateLimitedError
from pagerless_gateway.service import Gateway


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
        cache = None
        if cfg.cache.enabled:
            emb = embedder or _default_embedder()
            cache = SemanticCache(
                emb,
                threshold=cfg.cache.threshold,
                ttl_s=cfg.cache.ttl_s,
                max_entries=cfg.cache.max_entries,
            )
        app.state.gateway = Gateway(cfg, used, cache)
        yield
        shutdown_telemetry()

    app = FastAPI(title="Pagerless Gateway", lifespan=lifespan)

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
        if body.stream:
            return _error(400, "invalid_request", "streaming is not supported yet")
        if body.model != "auto" and body.model not in cfg.routes:
            return _error(404, "model_not_found", f"unknown model {body.model!r}")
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


def _default_embedder() -> QueryEmbedder:
    """bge-small through Copilot's embedder (needs the ``models`` extra: torch)."""
    from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder

    return SentenceTransformerEmbedder()
