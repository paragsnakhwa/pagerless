"""A ``ModelClient`` that calls the Pagerless Gateway over its OpenAI-compatible API.

Services ask for logical names (``copilot-answer``, ``auto``); the Gateway picks the backend.
The current trace context travels in a ``traceparent`` header, so the Gateway's spans join
the caller's trace.

Configuration: ``PAGERLESS_GATEWAY_URL`` (e.g. ``http://localhost:8090``) and optionally
``PAGERLESS_CLIENT_ID`` (the name the Gateway rate-limits you under).
"""

from __future__ import annotations

import os
import time

import httpx

from pagerless_core.model_client import ChatMessage, Completion, ModelRefusedError
from pagerless_core.tracing import inject_context


class GatewayError(RuntimeError):
    def __init__(self, status: int, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(f"Gateway {status}: {message}")
        self.status = status
        self.retry_after_s = retry_after_s


def gateway_url() -> str | None:
    return os.environ.get("PAGERLESS_GATEWAY_URL")


class GatewayModelClient:
    metered_upstream = True
    """The Gateway's own span counts each call; ``TracedModelClient`` reads this flag."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        client_id: str | None = None,
        http: httpx.Client | None = None,
    ) -> None:
        url = base_url or gateway_url()
        if not url:
            raise RuntimeError("set PAGERLESS_GATEWAY_URL to use GatewayModelClient")
        self._http = http or httpx.Client(base_url=url, timeout=httpx.Timeout(120.0, connect=5.0))
        self._client_id = client_id or os.environ.get("PAGERLESS_CLIENT_ID", "pagerless")

    def route(self, logical: str) -> str:
        """The Gateway owns the route table, so the logical name is all this side knows."""
        return logical

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        body = {
            "model": model,
            "messages": [{"role": m.role.value, "content": m.content} for m in messages],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        headers = {"x-client-id": self._client_id, **inject_context()}
        t0 = time.perf_counter()
        r = self._http.post("/v1/chat/completions", json=body, headers=headers)
        latency_ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            error = (
                r.json().get("error", {})
                if r.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            message = str(error.get("message", r.text[:200]))
            if r.status_code == 422:
                raise ModelRefusedError(message)
            retry = r.headers.get("retry-after")
            raise GatewayError(r.status_code, message, float(retry) if retry else None)
        data = r.json()
        meta = data.get("pagerless", {})
        usage = data["usage"]
        return Completion(
            text=data["choices"][0]["message"]["content"],
            model=str(data["model"]),
            input_tokens=int(usage["prompt_tokens"]),
            output_tokens=int(usage["completion_tokens"]),
            latency_ms=latency_ms,
            cost_usd=meta.get("cost_usd"),
            cached=str(meta.get("cache", "")).startswith("hit"),
        )
