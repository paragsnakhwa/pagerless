"""A ``ModelClient`` backed by the Google Gemini API (REST ``generateContent``).

Plain httpx instead of the Google SDK: one endpoint, and retries and throttling stay
explicit and testable. The free tier has low per-minute and per-day request quotas, so
the client spaces requests out and retries 429 and 5xx responses with backoff. A daily
quota is not worth retrying for minutes, so it raises ``QuotaExhaustedError`` at once.

Configuration (environment):
  GEMINI_API_KEY            credentials (GOOGLE_API_KEY also works); sent as a header,
                            never in the URL
  PAGERLESS_GEMINI_RPM      requests per minute to stay under (default 10)
  PAGERLESS_MODEL_<NAME>    override a route, as for the Anthropic client

Free-tier prompts may be used by Google to improve its products. Pagerless only sends
public runbooks and postmortems, so that is acceptable here; don't send private data.
"""

from __future__ import annotations

import os
import random
import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

import httpx

from pagerless_core.model_client import (
    ChatMessage,
    Completion,
    ModelRefusedError,
    Role,
    resolve_route,
)

API_BASE = "https://generativelanguage.googleapis.com/v1beta"

# Answerer and judge are different models on purpose (a model grading its own answers
# tends to be lenient). Both have a free tier; 3.1 Pro has none.
DEFAULT_ROUTES: Mapping[str, str] = {
    "copilot-answer": "gemini-3.1-flash-lite",
    "judge": "gemini-3.5-flash",
    "triage-planner": "gemini-3.5-flash",
}

# USD per million tokens (input, output) on the paid Standard tier, prompts <= 200k,
# from ai.google.dev/gemini-api/docs/pricing on 2026-11-30. Output includes thinking tokens.
# Free-tier calls cost $0; Bench reports these list prices so numbers compare across providers.
PRICES_PER_MTOK: Mapping[str, tuple[float, float]] = {
    "gemini-3.5-flash": (1.50, 9.00),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3-flash-preview": (0.50, 3.00),
    "gemini-3.1-pro-preview": (2.00, 12.00),
}

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_BLOCKED_FINISH = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"})

ThinkingLevel = Literal["minimal", "low", "medium", "high"]


def has_credentials() -> bool:
    return bool(_api_key())


def _api_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    price = PRICES_PER_MTOK.get(_base_model(model))
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000


def _base_model(model: str) -> str:
    """``models/gemini-3.5-flash-001`` -> ``gemini-3.5-flash`` for price lookup."""
    model = model.removeprefix("models/")
    return re.sub(r"-\d{3}$", "", model)


def _is_gemini_2(model: str) -> bool:
    """Models that take ``temperature`` and reject ``thinkingLevel`` (Gemini 2.x, Gemma)."""
    return model.startswith(("gemini-2", "gemma-"))


class QuotaExhaustedError(RuntimeError):
    """A per-day quota is used up; retrying today won't help (resets at midnight Pacific)."""


class GeminiAPIError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Gemini API {status}: {message}")
        self.status = status


class Throttle:
    """Keeps at least ``60 / rpm`` seconds between request starts."""

    def __init__(
        self,
        rpm: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval = 60.0 / rpm if rpm > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None

    def wait(self) -> None:
        now = self._clock()
        if self._last is not None:
            gap = self._last + self.interval - now
            if gap > 0:
                self._sleep(gap)
                now += gap
        self._last = now


def retry_delay(
    response: httpx.Response, attempt: int, base: float = 2.0, cap: float = 60.0
) -> float:
    """Server-suggested delay if present (Retry-After or RetryInfo), else jittered backoff."""
    header = response.headers.get("retry-after")
    if header:
        try:
            return min(float(header), cap)
        except ValueError:
            pass
    for detail in _error_details(response):
        if detail.get("@type", "").endswith("RetryInfo"):
            m = re.fullmatch(r"([\d.]+)s", str(detail.get("retryDelay", "")))
            if m:
                return min(float(m.group(1)) + 1.0, cap)
    return min(base * 2.0**attempt, cap) * random.uniform(0.5, 1.0)


def is_daily_quota(response: httpx.Response) -> bool:
    for detail in _error_details(response):
        if detail.get("@type", "").endswith("QuotaFailure"):
            for v in detail.get("violations", []):
                if "PerDay" in str(v.get("quotaId", "")):
                    return True
    return False


def _error_details(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        details = response.json().get("error", {}).get("details", [])
    except ValueError:
        return []
    return [d for d in details if isinstance(d, dict)]


def _error_message(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return response.text[:300]


class GeminiModelClient:
    def __init__(
        self,
        http: httpx.Client | None = None,
        routes: Mapping[str, str] = DEFAULT_ROUTES,
        *,
        api_key: str | None = None,
        rpm: float | None = None,
        max_retries: int = 6,
        thinking_level: ThinkingLevel | None = "low",
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        key = api_key or _api_key()
        if not key:
            raise RuntimeError("set GEMINI_API_KEY to use GeminiModelClient")
        self._http = http or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))
        self._headers = {"x-goog-api-key": key, "content-type": "application/json"}
        self._routes = routes
        self._max_retries = max_retries
        self._thinking_level = thinking_level
        self._sleep = sleep
        if rpm is None:
            rpm = float(os.environ.get("PAGERLESS_GEMINI_RPM", "10"))
        self._throttle = Throttle(rpm, clock=clock, sleep=sleep)
        self.retries = 0
        """Retries taken so far; Bench reports it so rate-limit pain is visible."""

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        """Call the model behind logical name ``model``."""
        return self.complete_model(
            messages,
            model_id=resolve_route(model, self._routes),
            max_tokens=max_tokens,
            temperature=temperature,
        )

    def complete_model(
        self,
        messages: list[ChatMessage],
        *,
        model_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        """Call a concrete Gemini model id.

        Gemini 2.x gets ``temperature``. Gemini 3+ keeps its default, because Google advises
        against lowering it there; ``thinking_level`` sets its reasoning depth instead.
        Thinking tokens count toward ``max_tokens`` and are billed as output.
        """
        body = self._body(messages, model_id, max_tokens, temperature)
        url = f"{API_BASE}/models/{model_id}:generateContent"
        t0 = time.perf_counter()
        data = self._post(url, body)
        latency_ms = (time.perf_counter() - t0) * 1000
        return self._parse(data, model_id, latency_ms)

    def _body(
        self, messages: list[ChatMessage], model_id: str, max_tokens: int, temperature: float
    ) -> dict[str, Any]:
        system = "\n\n".join(m.content for m in messages if m.role is Role.SYSTEM)
        contents = [
            {"role": "user" if m.role is Role.USER else "model", "parts": [{"text": m.content}]}
            for m in messages
            if m.role is not Role.SYSTEM
        ]
        config: dict[str, Any] = {"maxOutputTokens": max_tokens}
        if _is_gemini_2(model_id):
            config["temperature"] = temperature
        elif self._thinking_level is not None:
            config["thinkingConfig"] = {"thinkingLevel": self._thinking_level}
        body: dict[str, Any] = {"contents": contents, "generationConfig": config}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        return body

    def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(self._max_retries + 1):
            self._throttle.wait()
            try:
                response = self._http.post(url, json=body, headers=self._headers)
            except httpx.TransportError:
                if attempt == self._max_retries:
                    raise
                self.retries += 1
                self._sleep(min(2.0 * 2.0**attempt, 60.0))
                continue
            if response.status_code == 200:
                result: dict[str, Any] = response.json()
                return result
            if response.status_code == 429 and is_daily_quota(response):
                raise QuotaExhaustedError(_error_message(response))
            if response.status_code not in RETRY_STATUSES or attempt == self._max_retries:
                raise GeminiAPIError(response.status_code, _error_message(response))
            self.retries += 1
            self._sleep(retry_delay(response, attempt))
        raise AssertionError("unreachable")

    @staticmethod
    def _parse(data: dict[str, Any], model_id: str, latency_ms: float) -> Completion:
        block = data.get("promptFeedback", {}).get("blockReason")
        if block:
            raise ModelRefusedError(f"{model_id} blocked the prompt: {block}")
        candidates = data.get("candidates") or []
        if not candidates:
            raise ModelRefusedError(f"{model_id} returned no candidates")
        cand = candidates[0]
        finish = cand.get("finishReason", "")
        if finish in _BLOCKED_FINISH:
            raise ModelRefusedError(f"{model_id} stopped the response: {finish}")
        parts = cand.get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not text and finish == "MAX_TOKENS":
            raise GeminiAPIError(200, f"{model_id} used max_tokens before writing any text")
        usage = data.get("usageMetadata", {})
        input_tokens = int(usage.get("promptTokenCount", 0))
        output_tokens = int(usage.get("candidatesTokenCount", 0)) + int(
            usage.get("thoughtsTokenCount", 0)
        )
        served = str(data.get("modelVersion") or model_id)
        return Completion(
            text=text,
            model=served,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_usd=cost_usd(served, input_tokens, output_tokens),
        )
