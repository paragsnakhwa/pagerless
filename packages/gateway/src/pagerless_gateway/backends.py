"""Backends: one object per upstream model. All expose the same async ``complete``.

Adapters turn each provider's failures into ``BackendError`` so the Gateway can decide
(fall back, trip the breaker) without knowing provider details.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Protocol

import httpx

from pagerless_core import ChatMessage, Completion
from pagerless_core.anthropic_client import AnthropicModelClient
from pagerless_core.gemini_client import GeminiAPIError, GeminiModelClient, QuotaExhaustedError
from pagerless_core.routing import ProviderClient
from pagerless_gateway.config import BackendSpec
from pagerless_gateway.errors import BackendError


class Backend(Protocol):
    @property
    def name(self) -> str: ...

    async def complete(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> Completion: ...


def cost_usd(spec: BackendSpec, input_tokens: int, output_tokens: int) -> float | None:
    if spec.price is None:
        return None
    return (input_tokens * spec.price.input + output_tokens * spec.price.output) / 1_000_000


class ProviderBackend:
    """Wraps a Pagerless provider client (Gemini or Anthropic), which is synchronous, in a
    worker thread. The Gateway does its own throttling, retries and fallback, so the wrapped
    client is built with both turned off."""

    def __init__(self, spec: BackendSpec, client: ProviderClient) -> None:
        self.name = spec.name
        self._spec = spec
        self._client = client

    async def complete(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> Completion:
        try:
            return await asyncio.to_thread(
                self._client.complete_model,
                messages,
                model_id=self._spec.model_id,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        except QuotaExhaustedError as e:
            raise BackendError(f"{self.name}: daily quota exhausted ({e})") from e
        except GeminiAPIError as e:
            raise BackendError(
                f"{self.name}: {e}", retryable=e.status in {429, 500, 502, 503, 504}
            ) from e
        except httpx.HTTPError as e:
            raise BackendError(f"{self.name}: {type(e).__name__}: {e}") from e


class OpenAICompatBackend:
    """Any OpenAI-style ``/chat/completions`` server: Groq, vLLM, llama.cpp, or the stub."""

    def __init__(self, spec: BackendSpec, http: httpx.AsyncClient | None = None) -> None:
        if spec.base_url is None:
            raise ValueError(f"backend {spec.name!r}: openai-compat needs base_url")
        self.name = spec.name
        self._spec = spec
        self._url = spec.base_url.rstrip("/") + "/chat/completions"
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(spec.timeout_s, connect=5.0))
        self._headers = {"content-type": "application/json"}
        if spec.api_key_env:
            key = os.environ.get(spec.api_key_env)
            if not key:
                raise RuntimeError(f"backend {spec.name!r} needs {spec.api_key_env}")
            self._headers["authorization"] = f"Bearer {key}"

    async def complete(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> Completion:
        body: dict[str, Any] = {
            "model": self._spec.model_id,
            "messages": [{"role": m.role.value, "content": m.content} for m in messages],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        t0 = time.perf_counter()
        try:
            r = await self._http.post(self._url, json=body, headers=self._headers)
        except httpx.HTTPError as e:
            raise BackendError(f"{self.name}: {type(e).__name__}: {e}") from e
        latency_ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            transient = r.status_code in {429, 500, 502, 503, 504}
            raise BackendError(f"{self.name}: HTTP {r.status_code}", retryable=transient)
        data = r.json()
        usage = data.get("usage", {})
        i, o = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
        return Completion(
            text=data["choices"][0]["message"]["content"] or "",
            model=str(data.get("model", self._spec.model_id)),
            input_tokens=i,
            output_tokens=o,
            latency_ms=latency_ms,
            cost_usd=cost_usd(self._spec, i, o),
        )


def build_backend(spec: BackendSpec) -> Backend:
    if spec.kind == "gemini":
        client: ProviderClient = GeminiModelClient(max_retries=0, rpm=0)
        return ProviderBackend(spec, client)
    if spec.kind == "anthropic":
        return ProviderBackend(spec, AnthropicModelClient())
    return OpenAICompatBackend(spec)
