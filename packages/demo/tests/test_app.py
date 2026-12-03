"""The demo service: faults change metrics, logs, deploys and status the way alerts expect."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from pagerless_demo.app import Settings, create_app
from pagerless_demo.cli import replay

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(Settings(traffic_rps=0, pool_wait_s=0.05))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c


def _metric(text: str, name: str) -> float:
    m = re.search(rf"^{re.escape(name)} (\S+)$", text, re.M)
    assert m, name
    return float(m.group(1))


async def test_healthy_checkout_succeeds_and_is_counted(client: httpx.AsyncClient) -> None:
    r = await client.post("/checkout")
    assert r.status_code == 200 and r.json()["order_id"]
    text = (await client.get("/metrics")).text
    assert _metric(text, 'http_requests_total{route="/checkout",status="200"}') == 1.0
    assert _metric(text, "db_pool_size") == 10.0


async def test_latency_fault_slows_requests(client: httpx.AsyncClient) -> None:
    await client.post("/admin/faults/latency", params={"ms": 300})
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    assert (await client.post("/checkout")).status_code == 200
    assert loop.time() - t0 >= 0.3


async def test_pool_fault_exhausts_pool_and_fails_health(client: httpx.AsyncClient) -> None:
    await client.post("/admin/faults/pool")
    await asyncio.sleep(0.05)
    r = await client.post("/checkout")
    assert r.status_code == 503 and "pool exhausted" in r.json()["error"]
    assert (await client.get("/healthz")).status_code == 503
    assert _metric((await client.get("/metrics")).text, "db_pool_connections_in_use") == 10.0
    await client.delete("/admin/faults")
    await asyncio.sleep(0.01)
    assert (await client.get("/healthz")).status_code == 200


async def test_bad_config_fault_fails_payments_and_records_deploy(
    client: httpx.AsyncClient,
) -> None:
    await client.post("/admin/faults/bad-config")
    r = await client.post("/checkout")
    assert r.status_code == 502 and "payment_timeout_ms=10" in r.json()["error"]
    deploys = (await client.get("/admin/deploys")).json()
    assert [d["version"] for d in deploys] == ["v1", "v2"]
    errors = (await client.get("/admin/logs", params={"level": "error"})).json()
    assert "payment gateway timeout" in errors[-1]["message"]


def test_replay_posts_a_recorded_payload(tmp_path: Path) -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(202)

    alert = tmp_path / "a.json"
    alert.write_text(json.dumps({"status": "firing", "alerts": [{"labels": {}}]}))
    r = replay(alert, "http://x/alerts", httpx.Client(transport=httpx.MockTransport(handler)))
    assert r.status_code == 202 and seen[0]["status"] == "firing"

    bad = tmp_path / "b.json"
    bad.write_text("{}")
    with pytest.raises(ValueError, match="Alertmanager"):
        replay(bad, "http://x/alerts")
