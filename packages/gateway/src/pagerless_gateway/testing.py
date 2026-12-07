"""Test helpers shared by the Gateway tests and the load test: fake embedder, small config."""

from __future__ import annotations

import hashlib
import re

import numpy as np

from pagerless_core import ChatMessage, Role
from pagerless_gateway.cache import Vector
from pagerless_gateway.config import (
    BackendSpec,
    BreakerSettings,
    CacheSettings,
    GatewayConfig,
    LimitSettings,
    Price,
)
from pagerless_gateway.stub import StubBackend


class BagOfWordsEmbedder:
    """Deterministic stand-in for bge-small: similar word sets give similar vectors."""

    dim = 256

    def embed_query(self, text: str) -> Vector:
        v = np.zeros(self.dim, dtype=np.float32)
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dim] += 1.0
        norm = np.linalg.norm(v)
        return v / norm if norm else v


def user(text: str) -> list[ChatMessage]:
    return [ChatMessage(role=Role.USER, content=text)]


def make_config(**overrides: object) -> GatewayConfig:
    spec = {
        "backends": [
            BackendSpec(
                name="small", kind="openai-compat", model_id="small-1", base_url="http://x",
                price=Price(input=0.25, output=1.5),
            ),
            BackendSpec(
                name="big", kind="openai-compat", model_id="big-1", base_url="http://x",
                price=Price(input=1.5, output=9.0),
            ),
        ],
        "routes": {
            "cheap": ["small", "big"],
            "frontier": ["big", "small"],
            "copilot-answer": ["small"],
            "judge": ["big"],
        },
        "cache": CacheSettings(threshold=0.8),
        "limits": LimitSettings(tokens_per_minute=6000, burst_tokens=2000),
        "breaker": BreakerSettings(failure_threshold=2, cooldown_s=10),
    }  # fmt: skip
    spec.update(overrides)
    cfg = GatewayConfig(**spec)  # type: ignore[arg-type]
    cfg.validate_routes()
    return cfg


def make_stubs(cfg: GatewayConfig, **kw: float) -> dict[str, StubBackend]:
    return {b.name: StubBackend(b, latency_s=0.0, **kw) for b in cfg.backends}  # type: ignore[arg-type]
