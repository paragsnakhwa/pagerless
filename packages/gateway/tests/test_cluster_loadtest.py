"""The Kubernetes load test pieces: the stub model server behind the real Gateway, and the
staged load generator, all in process (no cluster)."""

from __future__ import annotations

import httpx
import pytest

from pagerless_gateway import cluster_loadtest as clt
from pagerless_gateway.app import create_app
from pagerless_gateway.backends import OpenAICompatBackend
from pagerless_gateway.config import CacheSettings, LimitSettings
from pagerless_gateway.stub_server import create_app as create_stub
from pagerless_gateway.testing import make_config

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_stages() -> None:
    stages = clt.parse_stages("30:4,60:48")
    assert stages == [(30.0, 4), (60.0, 48)]
    assert [clt.users_at(stages, t) for t in (0, 29.9, 30, 89.9, 90)] == [4, 4, 48, 48, 0]


async def test_stub_server_speaks_openai() -> None:
    stub = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_stub(latency_s=0)))
    r = await stub.post(
        "http://stub/v1/chat/completions",
        json={"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 50},
    )
    data = r.json()
    assert r.status_code == 200 and data["choices"][0]["message"]["content"]
    assert data["usage"]["completion_tokens"] == 50


async def test_load_generator_through_gateway_to_stub() -> None:
    cfg = make_config(cache=CacheSettings(enabled=False), limits=LimitSettings(enabled=False))
    stub_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_stub(latency_s=0.01)))
    backends = {
        b.name: OpenAICompatBackend(b.model_copy(update={"base_url": "http://stub/v1"}), stub_http)
        for b in cfg.backends
    }
    app = create_app(cfg, backends)
    async with app.router.lifespan_context(app):
        out = await clt.run(
            "http://gw",
            [(0.5, 2), (0.5, 4)],
            "copilot-answer",
            clt.KubeWatcher("gateway", None),  # no service account here: no samples
            transport=httpx.ASGITransport(app=app),
        )
    assert out["overall"]["ok"] > 10 and out["overall"]["errors_5xx"] == 0
    assert out["overall"]["by_backend"] == {"small": out["overall"]["ok"]}
    assert [w["users"] for w in out["windows"]] == [2]  # one 10 s window covers the 1 s run
    assert out["kube_samples"] == []
