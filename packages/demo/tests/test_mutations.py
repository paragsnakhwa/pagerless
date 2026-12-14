"""Mutating /admin endpoints: idempotency keys, the effects ledger and fault injection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest

from pagerless_demo.app import Settings, create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async for c in _client(Settings(traffic_rps=0, pool_wait_s=0.05)):
        yield c


def _key(k: str) -> dict[str, str]:
    return {"Idempotency-Key": k, "X-Pagerless-Run": "run-1", "X-Pagerless-Step": k}


async def test_same_key_applies_once(client: httpx.AsyncClient) -> None:
    for _ in range(3):
        r = await client.post("/admin/restart", headers=_key("k1"))
        assert r.status_code == 200
    assert r.headers["Idempotent-Replayed"] == "true"
    status = (await client.get("/admin/status")).json()
    assert status["restarts"] == 1
    effects = (await client.get("/admin/effects")).json()
    assert [e["kind"] for e in effects] == ["restart"]
    assert effects[0]["run"] == "run-1"


async def test_without_a_key_every_request_applies(client: httpx.AsyncClient) -> None:
    for _ in range(3):
        assert (await client.post("/admin/restart")).status_code == 200
    assert (await client.get("/admin/status")).json()["restarts"] == 3


async def test_key_reused_with_another_body_is_rejected(client: httpx.AsyncClient) -> None:
    r = await client.post("/admin/scale", json={"replicas": 2}, headers=_key("s"))
    assert r.status_code == 200
    r = await client.post("/admin/scale", json={"replicas": 3}, headers=_key("s"))
    assert r.status_code == 422
    assert (await client.get("/admin/status")).json()["replicas"] == 2


async def test_concurrent_same_key_gets_409() -> None:
    async for c in _client(Settings(traffic_rps=0, admin_delay_s=0.2)):
        first, second = await asyncio.gather(
            c.post("/admin/restart", headers=_key("k")),
            c.post("/admin/restart", headers=_key("k")),
        )
        assert sorted([first.status_code, second.status_code]) == [200, 409]
        assert (await c.get("/admin/status")).json()["restarts"] == 1


async def test_failed_validation_forgets_the_key(client: httpx.AsyncClient) -> None:
    r = await client.post("/admin/config", json={"version": "v9"}, headers=_key("c"))
    assert r.status_code == 404
    assert (await client.get("/admin/effects")).json() == []


async def test_config_rollback_records_a_deploy(client: httpx.AsyncClient) -> None:
    await client.post("/admin/faults/bad-config")
    r = await client.post("/admin/config", json={"version": "v1"}, headers=_key("c"))
    assert r.json()["from_version"] == "v2"
    deploys = (await client.get("/admin/deploys")).json()
    assert [d["version"] for d in deploys] == ["v1", "v2", "v1"]


async def test_freeze_blocks_bad_deploy(client: httpx.AsyncClient) -> None:
    await client.post("/admin/freeze", json={"frozen": True}, headers=_key("f"))
    assert (await client.post("/admin/faults/bad-config")).status_code == 423
    assert (await client.get("/admin/status")).json()["deploy_freeze"] is True


async def test_terminate_and_restart_free_the_pool(client: httpx.AsyncClient) -> None:
    await client.post("/admin/faults/pool")
    await asyncio.sleep(0.05)
    assert (await client.get("/admin/status")).json()["ready"] is False
    r = await client.post("/admin/transactions/terminate", headers=_key("t"))
    assert r.json()["terminated"] is True
    await asyncio.sleep(0.01)
    assert (await client.get("/admin/status")).json()["ready"] is True


async def test_page_is_recorded(client: httpx.AsyncClient) -> None:
    r = await client.post("/admin/pages", json={"summary": "help"}, headers=_key("p"))
    assert r.json()["page"] == 1


async def test_lost_answer_then_retry_is_a_replay() -> None:
    """``after`` mode: the change applies and the client sees 503; its retry is a replay."""
    async for c in _client(Settings(traffic_rps=0, admin_fail_rate=1.0, admin_fail_mode="after")):
        assert (await c.post("/admin/restart", headers=_key("k"))).status_code == 503
        r = await c.post("/admin/restart", headers=_key("k"))
        assert r.status_code == 200 and r.headers["Idempotent-Replayed"] == "true"
        assert (await c.get("/admin/status")).json()["restarts"] == 1


async def test_failure_before_apply_changes_nothing() -> None:
    async for c in _client(Settings(traffic_rps=0, admin_fail_rate=1.0, admin_fail_mode="before")):
        assert (await c.post("/admin/restart", headers=_key("k"))).status_code == 503
        assert (await c.get("/admin/status")).json()["restarts"] == 0
