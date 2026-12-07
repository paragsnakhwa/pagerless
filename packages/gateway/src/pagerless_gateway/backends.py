"""Backends: one object per upstream model. All expose the same async ``complete`` and
``stream``. ``stream`` yields text pieces, then one final ``Completion`` with the whole text
and usage. Only OpenAI-compatible servers (vLLM, llama.cpp, Groq) really stream; the Gemini and
Anthropic adapters wrap synchronous clients, so they yield the whole answer as one piece.

Adapters turn each provider's failures into ``BackendError`` so the Gateway can decide
(fall back, trip the breaker) without knowing provider details.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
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

    def stream(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> AsyncIterator[str | Completion]: ...


async def stream_whole(
    backend: Backend, messages: list[ChatMessage], *, max_tokens: int, temperature: float
) -> AsyncIterator[str | Completion]:
    """``stream`` for a backend that cannot stream: the whole answer as one piece."""
    c = await backend.complete(messages, max_tokens=max_tokens, temperature=temperature)
    yield c.text
    yield c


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

    def stream(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> AsyncIterator[str | Completion]:
        return stream_whole(self, messages, max_tokens=max_tokens, temperature=temperature)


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

    def _body(
        self, messages: list[ChatMessage], max_tokens: int, temperature: float
    ) -> dict[str, Any]:
        return {
            "model": self._spec.model_id,
            "messages": [{"role": m.role.value, "content": m.content} for m in messages],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

    async def complete(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> Completion:
        body = self._body(messages, max_tokens, temperature)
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

    async def stream(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float
    ) -> AsyncIterator[str | Completion]:
        """Server-sent events from ``stream: true``; usage comes in the last chunk
        (``stream_options.include_usage``, supported by vLLM, llama.cpp and Groq)."""
        body = self._body(messages, max_tokens, temperature)
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
        t0 = time.perf_counter()
        parts: list[str] = []
        usage: dict[str, Any] = {}
        model = self._spec.model_id
        try:
            async with self._http.stream("POST", self._url, json=body, headers=self._headers) as r:
                if r.status_code != 200:
                    transient = r.status_code in {429, 500, 502, 503, 504}
                    raise BackendError(f"{self.name}: HTTP {r.status_code}", retryable=transient)
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":  # read on to EOF: a break drops the pooled connection
                        continue
                    chunk = json.loads(data)
                    model = str(chunk.get("model") or model)
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        piece = (choice.get("delta") or {}).get("content")
                        if piece:
                            parts.append(piece)
                            yield piece
        except httpx.HTTPError as e:
            raise BackendError(f"{self.name}: {type(e).__name__}: {e}") from e
        i, o = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
        yield Completion(
            text="".join(parts),
            model=model,
            input_tokens=i,
            output_tokens=o,
            latency_ms=(time.perf_counter() - t0) * 1000,
            cost_usd=cost_usd(self._spec, i, o),
        )


def build_backend(spec: BackendSpec) -> Backend:
    if spec.kind == "gemini":
        client: ProviderClient = GeminiModelClient(max_retries=0, rpm=0)
        return ProviderBackend(spec, client)
    if spec.kind == "anthropic":
        return ProviderBackend(spec, AnthropicModelClient())
    return OpenAICompatBackend(spec)
