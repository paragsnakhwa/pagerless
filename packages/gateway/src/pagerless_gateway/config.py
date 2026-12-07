"""Gateway configuration: the route table, backends, and feature settings.

A *logical* model name (``copilot-answer``, ``judge``, ``triage-planner``, ``sift``) maps to
an ordered **chain** of backends. The first healthy backend serves the request; the rest are
fallbacks. The special name ``auto`` picks the ``cheap`` or ``frontier`` chain from the
request's size (see ``router.py``).

Defaults use free-tier Gemini (and Groq if ``GROQ_API_KEY`` is set), because no paid key
exists yet. ``PAGERLESS_GATEWAY_CONFIG=/path/to/gateway.yaml`` replaces the whole table.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import gemini_client


class Price(BaseModel):
    """USD per million tokens. Left out when the price is unknown, so cost shows as unknown."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    input: float = Field(ge=0)
    output: float = Field(ge=0)


class BackendSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: Literal["gemini", "anthropic", "openai-compat"]
    model_id: str
    base_url: str | None = None
    """openai-compat only: e.g. https://api.groq.com/openai/v1 or a vLLM server."""
    api_key_env: str | None = None
    price: Price | None = None
    rpm: float | None = None
    """Requests per minute this backend's plan allows. Beyond it the Gateway skips the
    backend (and falls back) instead of waiting for the provider to answer 429."""
    timeout_s: float = 30.0


class CacheSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    threshold: float = 0.92
    ttl_s: float = 3600.0
    max_entries: int = 2000
    cache_nonzero_temperature: bool = False
    skip_routes: tuple[str, ...] = ("sift",)
    """Logical names never cached. Two different alerts can be close in embedding space and
    still need different records, so Sift answers are never reused."""


class LimitSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    # Sized for an agent: a Triage incident is ~6 calls and ~10.5k tokens in ~12 s, each call
    # reserves prompt + max_tokens up front, and Bench runs incidents back to back. The old
    # 60k/20k (with 10 rpm) failed Triage's first run with 502s; its runs used 300k and 120 rpm.
    tokens_per_minute: float = 300_000
    burst_tokens: float = 100_000
    max_request_cost_usd: float | None = 0.50
    """Worst case (prompt + max_tokens at the first backend's price) one request may cost."""


class BreakerSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    failure_threshold: int = 5
    cooldown_s: float = 30.0


class AutoSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    complex_input_tokens: int = 800
    """Prompts at least this long (estimated) go to the frontier chain."""
    complex_turns: int = 6
    """Conversations with at least this many messages (agent loops) go to the frontier chain."""


class GatewayConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    backends: list[BackendSpec]
    routes: dict[str, list[str]]
    """Logical name -> backend names, in fallback order. Must include ``cheap`` and ``frontier``."""
    cache: CacheSettings = CacheSettings()
    limits: LimitSettings = LimitSettings()
    breaker: BreakerSettings = BreakerSettings()
    auto: AutoSettings = AutoSettings()
    max_requests_per_connection: int | None = Field(default=None, ge=1)
    """On average, close a client's keep-alive connection after this many requests. Behind a
    Kubernetes Service, a pooled connection stays on the pod it first reached, so replicas
    the HPA adds would get no traffic from existing clients; reconnecting spreads the load.
    None keeps connections open (one process, no Service in front)."""
    redis_url: str | None = None
    """When set (or ``PAGERLESS_REDIS_URL``), the cache and rate limits live in Redis and are
    shared by every Gateway replica; otherwise they are in memory (one replica)."""

    def validate_routes(self) -> None:
        names = {b.name for b in self.backends}
        for logical, chain in self.routes.items():
            unknown = [n for n in chain if n not in names]
            if unknown:
                raise ValueError(f"route {logical!r} names unknown backends {unknown}")
        for required in ("cheap", "frontier"):
            if required not in self.routes:
                raise ValueError(f"routes must define {required!r} (used by model 'auto')")

    def backend(self, name: str) -> BackendSpec:
        for b in self.backends:
            if b.name == name:
                return b
        raise KeyError(name)


def _gemini(name: str, model_id: str, rpm: float) -> BackendSpec:
    price = gemini_client.PRICES_PER_MTOK[model_id]
    return BackendSpec(
        name=name, kind="gemini", model_id=model_id, price=Price(input=price[0], output=price[1]),
        rpm=rpm,
    )  # fmt: skip


def default_config() -> GatewayConfig:
    """Gemini on a paid (prepaid) key, plus Groq as a second provider when its key is present,
    plus the ``sift`` route when ``PAGERLESS_SIFT_URL`` points at the local Sift server
    (e.g. ``http://localhost:8091/v1``); without it ``sift`` is an unknown model.

    120 requests per minute per model is well under Gemini's paid tier-1 limits and is what
    Triage runs needed. On the free tier (10-15 rpm) set ``PAGERLESS_GATEWAY_RPM``."""
    rpm = float(os.environ.get("PAGERLESS_GATEWAY_RPM", "120"))
    backends = [
        _gemini("gemini-flash-lite", "gemini-3.1-flash-lite", rpm=rpm),
        _gemini("gemini-flash", "gemini-3.5-flash", rpm=rpm),
    ]
    cheap = ["gemini-flash-lite"]
    frontier = ["gemini-flash"]
    if os.environ.get("GROQ_API_KEY"):
        backends.append(
            BackendSpec(
                name="groq-llama",
                kind="openai-compat",
                model_id="llama-3.3-70b-versatile",
                base_url="https://api.groq.com/openai/v1",
                api_key_env="GROQ_API_KEY",
                rpm=30,
            )
        )
        cheap.append("groq-llama")
        frontier.append("groq-llama")
    # Cross-fallback: if the frontier model is throttled, a cheap one answers rather than 5xx.
    frontier.append("gemini-flash-lite")
    routes = {
        "cheap": cheap,
        "frontier": frontier,
        "copilot-answer": cheap,
        "judge": frontier,
        "triage-planner": frontier,
    }
    if sift_url := os.environ.get("PAGERLESS_SIFT_URL"):
        # The fine-tuned model on llama.cpp (or vLLM). No frontier fallback on purpose: when
        # Sift fails, Triage reads the raw alert instead of paying for a second conversion.
        backends.append(
            BackendSpec(
                name="sift-local",
                kind="openai-compat",
                model_id="sift",
                base_url=sift_url,
                price=Price(input=0, output=0),
                timeout_s=float(os.environ.get("PAGERLESS_SIFT_TIMEOUT_S", "20")),
            )
        )
        routes["sift"] = ["sift-local"]
    cfg = GatewayConfig(
        backends=backends,
        routes=routes,
        redis_url=os.environ.get("PAGERLESS_REDIS_URL"),
    )
    cfg.validate_routes()
    return cfg


def load_config(path: Path | None = None) -> GatewayConfig:
    path = path or (Path(p) if (p := os.environ.get("PAGERLESS_GATEWAY_CONFIG")) else None)
    if path is None:
        return default_config()
    cfg = GatewayConfig.model_validate(yaml.safe_load(path.read_text()))
    if cfg.redis_url is None and (url := os.environ.get("PAGERLESS_REDIS_URL")):
        cfg = cfg.model_copy(update={"redis_url": url})
    cfg.validate_routes()
    return cfg
