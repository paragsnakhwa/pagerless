"""LiveBackend against the real demo service (in process) and a stubbed Prometheus."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest

from pagerless_demo.app import Settings, create_app
from pagerless_triage.backends.base import UnknownServiceError
from pagerless_triage.backends.live import LiveBackend

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _prometheus(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/api/v1/query_range"
    assert 'service="checkout"' in request.url.params["query"]
    values = [[1000.0, "0.5"], [1005.0, "NaN"], [1010.0, "1"]]
    return httpx.Response(200, json={"status": "success", "data": {"result": [{"values": values}]}})


@pytest.fixture
async def backend() -> AsyncIterator[tuple[LiveBackend, httpx.AsyncClient]]:
    app = create_app(Settings(traffic_rps=40, pool_wait_s=0.1))
    demo = httpx.ASGITransport(app=app)
    prom = httpx.MockTransport(_prometheus)
    client = httpx.AsyncClient(mounts={"http://checkout": demo, "http://prometheus": prom})
    async with app.router.lifespan_context(app), client:
        yield LiveBackend("http://prometheus", {"checkout": "http://checkout"}, client), client


async def test_metrics_drop_nan_points(backend: tuple[LiveBackend, httpx.AsyncClient]) -> None:
    live, _ = backend
    series = await live.query_metrics("checkout", "db_pool_utilization", 30)
    assert [p.value for p in series.points] == [0.5, 1.0]
    assert series.latest == 1.0 and series.max == 1.0


async def test_unknown_service_never_reaches_promql(
    backend: tuple[LiveBackend, httpx.AsyncClient],
) -> None:
    live, _ = backend
    with pytest.raises(UnknownServiceError):
        await live.query_metrics('checkout"} or vector(1) #', "error_rate", 30)


async def test_pool_fault_shows_in_logs_and_pod_status(
    backend: tuple[LiveBackend, httpx.AsyncClient],
) -> None:
    live, client = backend
    await client.post("http://checkout/admin/faults/pool")
    await asyncio.sleep(0.6)
    pods = await live.get_pod_status("checkout")
    assert pods.pods[0].ready is False
    assert "10/10" in pods.pods[0].detail
    logs = await live.search_logs("checkout", "exhausted", 30, 10)
    assert logs.untrusted and logs.lines
    assert all("exhausted" in line.message for line in logs.lines)


async def test_bad_config_fault_records_a_deploy(
    backend: tuple[LiveBackend, httpx.AsyncClient],
) -> None:
    live, client = backend
    await client.post("http://checkout/admin/faults/bad-config")
    deploys = await live.list_recent_deploys("checkout", 1)
    assert [d.version for d in deploys.deploys] == ["v1", "v2"]
    await client.delete("http://checkout/admin/faults")
    deploys = await live.list_recent_deploys("checkout", 1)
    assert deploys.deploys[-1].description == "rollback to v1"
