"""Durable execution: plans, retries, the Postgres store, the worker, crash recovery.

The checkout demo runs in process (httpx ASGI transport). A "crash" is a hook that raises
``SimulatedCrash`` at a named point: the worker stops dead without releasing its lease,
like a killed process, and a second worker has to recover the run.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from pagerless_demo.app import Settings, create_app
from pagerless_triage.agent_types import ActionKind, ActionProposal
from pagerless_triage.execution import ActionQueue
from pagerless_triage.execution.ops import Target
from pagerless_triage.execution.plans import Step, build_plan, ref, resolve_args
from pagerless_triage.execution.retry import (
    PermanentError,
    RetriesExhaustedError,
    RetryableError,
    RetryPolicy,
    with_retries,
)
from pagerless_triage.execution.store import ActionStore, LeaseLostError
from pagerless_triage.execution.worker import CRASH_POINTS, Worker

pytestmark = pytest.mark.anyio
FAST = RetryPolicy(max_attempts=4, base_s=0.01, cap_s=0.02)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class SimulatedCrash(BaseException):
    pass


def proposal(kind: ActionKind, target: str = "checkout") -> ActionProposal:
    return ActionProposal(kind=kind, target=target, reason="test")


@pytest.fixture
async def checkout() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(Settings(traffic_rps=0, pool_wait_s=0.05))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://checkout") as c,
    ):
        yield c


def target(client: httpx.AsyncClient, send_keys: bool = True) -> Target:
    return Target(
        {"checkout": "http://checkout"},
        client=client,
        send_keys=send_keys,
        verify_timeout_s=0.3,
        verify_interval_s=0.02,
    )


def worker(store: ActionStore, client: httpx.AsyncClient, **kw: Any) -> Worker:
    send_keys = kw.pop("send_keys", True)
    kw.setdefault("lease_s", 0.3)
    kw.setdefault("policy", FAST)
    return Worker(store, target(client, send_keys), rng=random.Random(1), **kw)


async def effects(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    return list((await client.get("/admin/effects")).json())


async def status(client: httpx.AsyncClient) -> dict[str, Any]:
    return dict((await client.get("/admin/status")).json())


# --- Plans and retries (no database) ------------------------------------------------------


def test_every_action_kind_has_a_plan() -> None:
    for kind in ActionKind:
        plan = build_plan(proposal(kind, "deploy-002"), "checkout")
        assert plan.steps, kind
        assert len({s.name for s in plan.steps}) == len(plan.steps)


def test_refs_resolve_from_saved_results() -> None:
    args = {"replicas": ref("snapshot.replicas", add=1), "nested": {"v": ref("r.to_version")}}
    out = resolve_args(args, {"snapshot": {"replicas": 2}, "r": {"to_version": "v1"}})
    assert out == {"replicas": 3, "nested": {"v": "v1"}}
    with pytest.raises(KeyError):
        resolve_args(args, {})


def test_undo_reads_the_snapshot_not_live_state() -> None:
    plan = build_plan(proposal(ActionKind.ROLLBACK_DEPLOY, "deploy-002"), "checkout")
    undo = plan.step("set_config").undo
    assert undo is not None and undo.args["version"] == {"$ref": "snapshot.config_version"}
    assert plan.steps[0].name == "snapshot"


async def test_retries_retryable_then_succeeds() -> None:
    calls = 0

    async def flaky() -> int:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RetryableError("503")
        return 7

    assert await with_retries(flaky, FAST) == 7
    assert calls == 3


async def test_permanent_errors_are_not_retried() -> None:
    calls = 0

    async def bad() -> None:
        nonlocal calls
        calls += 1
        raise PermanentError("404")

    with pytest.raises(PermanentError):
        await with_retries(bad, FAST)
    assert calls == 1


async def test_retries_give_up() -> None:
    async def down() -> None:
        raise RetryableError("503")

    with pytest.raises(RetriesExhaustedError) as e:
        await with_retries(down, FAST)
    assert e.value.attempts == FAST.max_attempts


def test_backoff_is_capped_and_jittered() -> None:
    p = RetryPolicy(base_s=0.2, cap_s=1.0)
    rng = random.Random(0)
    waits = [p.delay(n, rng) for n in range(1, 10)]
    assert all(0 <= w <= 1.0 for w in waits)
    assert len(set(waits)) == len(waits)


# --- Store ----------------------------------------------------------------------------------


async def test_same_approval_twice_is_one_run(store: ActionStore) -> None:
    q = ActionQueue(store)
    p = proposal(ActionKind.RESTART_POD)
    a = await q.submit("inc-1", 0, p, "checkout")
    b = await q.submit("inc-1", 0, p, "checkout")
    assert a == b
    assert len(await store.list_runs()) == 1


async def test_only_one_worker_claims_a_run(store: ActionStore, pg_dsn: str) -> None:
    await ActionQueue(store).submit("inc-1", 0, proposal(ActionKind.RESTART_POD), "checkout")
    others = [await ActionStore.connect(pg_dsn, store._schema) for _ in range(5)]
    try:
        claims = await asyncio.gather(*(s.claim(f"w{i}", 30) for i, s in enumerate(others)))
    finally:
        for s in others:
            await s.close()
    assert sum(c is not None for c in claims) == 1


async def test_stale_worker_is_fenced_out(store: ActionStore) -> None:
    await ActionQueue(store).submit("inc-1", 0, proposal(ActionKind.RESTART_POD), "checkout")
    first = await store.claim("old", 0.05)
    assert first is not None
    await asyncio.sleep(0.1)  # lease expires; "old" is paused, not dead
    second = await store.claim("new", 30)
    assert second is not None and second.lease.fence == first.lease.fence + 1
    with pytest.raises(LeaseLostError):
        await store.step_done(first.lease, 0, {"stale": True}, 1)
    assert await store.heartbeat(first.lease, 1) is False
    run = await store.get(first.lease.run_id)
    assert run is not None and run.steps[0].result is None


# --- Worker against the demo service --------------------------------------------------------


async def test_rollback_succeeds(store: ActionStore, checkout: httpx.AsyncClient) -> None:
    await checkout.post("/admin/faults/bad-config")
    p = proposal(ActionKind.ROLLBACK_DEPLOY, "deploy-002")
    run_id = await ActionQueue(store).submit("inc-1", 0, p, "checkout")
    assert await worker(store, checkout).run_once() == run_id
    run = await store.get(run_id)
    assert run is not None and run.status == "succeeded", run
    s = await status(checkout)
    assert s["config_version"] == "v1" and s["deploy_freeze"] is False
    assert [e["step"] for e in await effects(checkout)] == ["freeze", "set_config", "unfreeze"]


async def test_failed_verify_undoes_in_reverse(
    store: ActionStore, checkout: httpx.AsyncClient
) -> None:
    """Rolling back config doesn't fix a stuck pool, so verify fails and the saga undoes."""
    await checkout.post("/admin/faults/bad-config")
    await checkout.post("/admin/faults/pool")
    p = proposal(ActionKind.ROLLBACK_DEPLOY, "deploy-002")
    run_id = await ActionQueue(store).submit("inc-1", 0, p, "checkout")
    await worker(store, checkout).run_once()
    run = await store.get(run_id)
    assert run is not None and run.status == "compensated", run
    assert run.error and "verify failed" in run.error
    steps = [e["step"] for e in await effects(checkout)]
    assert steps == ["freeze", "set_config", "set_config:undo", "freeze:undo"]
    s = await status(checkout)
    assert s["config_version"] == "v2" and s["deploy_freeze"] is False  # as found


async def test_bad_target_fails_without_side_effects(
    store: ActionStore, checkout: httpx.AsyncClient
) -> None:
    p = proposal(ActionKind.ROLLBACK_DEPLOY, "deploy-999")
    run_id = await ActionQueue(store).submit("inc-1", 0, p, "checkout")
    await worker(store, checkout).run_once()
    run = await store.get(run_id)
    assert run is not None and run.status == "failed"
    assert await effects(checkout) == []


async def test_irreversible_step_is_reported(
    store: ActionStore, checkout: httpx.AsyncClient
) -> None:
    await checkout.post("/admin/faults/latency")
    await checkout.post("/admin/faults/pool")  # restart frees it; keep it stuck below
    p = proposal(ActionKind.RESTART_POD)
    run_id = await ActionQueue(store).submit("inc-1", 0, p, "checkout")

    def keep_stuck(at: str, step: Step) -> None:
        if at == "after_record" and step.name == "restart":
            # the stuck job comes straight back after the restart
            asyncio.get_running_loop().create_task(checkout.post("/admin/faults/pool"))

    await worker(store, checkout, crash=keep_stuck).run_once()
    run = await store.get(run_id)
    assert run is not None and run.status == "failed"
    assert run.error and "can't be undone: restart" in run.error


async def test_lost_answers_are_retried_and_replayed(
    store: ActionStore,
) -> None:
    app = create_app(Settings(traffic_rps=0, admin_fail_rate=0.5, admin_fail_mode="after"))
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://checkout") as c,
    ):
        q = ActionQueue(store)
        ids = [
            await q.submit(f"inc-{i}", 0, proposal(ActionKind.ESCALATE, "oncall"), "checkout")
            for i in range(10)
        ]
        w = worker(store, c, policy=RetryPolicy(max_attempts=10, base_s=0.001, cap_s=0.002))
        for _ in ids:
            await w.run_once()
        runs = [await store.get(i) for i in ids]
        assert all(r is not None and r.status == "succeeded" for r in runs)
        pages = [e for e in await effects(c) if e["kind"] == "page"]
        assert len(pages) == 10  # one per run, despite lost answers
        assert w.stats.retries > 0 and w.stats.replays > 0


@pytest.mark.parametrize("point", ["before_call", "after_call", "after_record"])
@pytest.mark.parametrize("step_name", ["freeze", "set_config", "unfreeze"])
async def test_crash_anywhere_recovers_without_duplicates(
    store: ActionStore, checkout: httpx.AsyncClient, point: str, step_name: str
) -> None:
    await checkout.post("/admin/faults/bad-config")
    p = proposal(ActionKind.ROLLBACK_DEPLOY, "deploy-002")
    run_id = await ActionQueue(store).submit("inc-1", 0, p, "checkout")

    def crash(at: str, step: Step) -> None:
        if at == point and step.name == step_name:
            raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        await worker(store, checkout, crash=crash, lease_s=0.2).run_once()
    await asyncio.sleep(0.25)  # the dead worker's lease runs out
    assert await worker(store, checkout).run_once() == run_id
    run = await store.get(run_id)
    assert run is not None and run.status == "succeeded" and run.claims == 2
    per_step = Counter(e["step"] for e in await effects(checkout))
    assert per_step == {"freeze": 1, "set_config": 1, "unfreeze": 1}


async def test_crash_during_undo_recovers(store: ActionStore, checkout: httpx.AsyncClient) -> None:
    await checkout.post("/admin/faults/bad-config")
    await checkout.post("/admin/faults/pool")
    p = proposal(ActionKind.ROLLBACK_DEPLOY, "deploy-002")
    run_id = await ActionQueue(store).submit("inc-1", 0, p, "checkout")

    def crash(at: str, step: Step) -> None:
        if at == "after_undo" and step.name == "set_config":
            raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        await worker(store, checkout, crash=crash, lease_s=0.2).run_once()
    await asyncio.sleep(0.25)
    await worker(store, checkout).run_once()
    run = await store.get(run_id)
    assert run is not None and run.status == "compensated"
    per_step = Counter(e["step"] for e in await effects(checkout))
    assert per_step == {"freeze": 1, "set_config": 1, "set_config:undo": 1, "freeze:undo": 1}


async def test_without_keys_a_crash_duplicates_the_restart(
    store: ActionStore, checkout: httpx.AsyncClient
) -> None:
    """The control: same crash, no idempotency key, and the pod restarts twice."""
    run_id = await ActionQueue(store).submit(
        "inc-1", 0, proposal(ActionKind.RESTART_POD), "checkout"
    )

    def crash(at: str, step: Step) -> None:
        if at == "after_call" and step.name == "restart":
            raise SimulatedCrash

    w1 = worker(store, checkout, crash=crash, lease_s=0.2, send_keys=False)
    with pytest.raises(SimulatedCrash):
        await w1.run_once()
    await asyncio.sleep(0.25)
    await worker(store, checkout, send_keys=False).run_once()
    run = await store.get(run_id)
    assert run is not None and run.status == "succeeded"
    assert (await status(checkout))["restarts"] == 2


def test_crash_points_are_named() -> None:
    assert set(CRASH_POINTS) >= {"before_call", "after_call", "after_record"}


# --- End to end: alert -> agent -> human approval -> durable run -> real change ------------


async def test_approval_queues_a_durable_run_that_restarts_the_pod(
    store: ActionStore, checkout: httpx.AsyncClient
) -> None:
    import json
    from pathlib import Path

    from mcp import Client

    from pagerless_triage.agent import LangGraphTriageAgent
    from pagerless_triage.backends.simulator import SimulatorBackend, load_scenario
    from pagerless_triage.runbooks import RunbookSearch
    from pagerless_triage.server import build_server
    from pagerless_triage.testing import ScriptedModel, finish, tool
    from pagerless_triage.webhook import create_app as create_webhook

    backend = SimulatorBackend(load_scenario("checkout-pool-exhaustion"))
    server = build_server(backend, RunbookSearch(lambda q, k: [], "fake"))
    model = ScriptedModel(
        [
            tool("get_pod_status", service="checkout"),
            finish([{"kind": "restart_pod", "target": "checkout-7d9f8b6c5-x2x4p", "reason": "r"}]),
        ]
    )
    agent = LangGraphTriageAgent(
        model, lambda: Client(server), backend.services, actions=ActionQueue(store)
    )
    alerts = Path(__file__).parents[3] / "deploy/demo/alerts/checkout-pool-exhausted.json"
    app = create_webhook(agent=agent, actions=store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://triage"
    ) as hook:
        rec_id = (await hook.post("/alerts", json=json.loads(alerts.read_text()))).json()[
            "received"
        ][0]
        for _ in range(200):
            rec = (await hook.get(f"/incidents/{rec_id}")).json()
            if rec["triage"] != "investigating":
                break
            await asyncio.sleep(0.02)
        assert rec["triage"] == "awaiting_approval", rec
        done = (await hook.post(f"/incidents/{rec_id}/decisions", json={"approve": [True]})).json()
        decision = done["result"]["decisions"][0]
        assert decision["simulated"] is None and decision["run_id"].startswith("act-")
        assert (await hook.get("/actions")).json()[0]["status"] == "pending"

        assert await worker(store, checkout).run_once() == decision["run_id"]
        detail = (await hook.get(f"/actions/{decision['run_id']}")).json()
        assert detail["run"]["status"] == "succeeded"
        assert [e["event"] for e in detail["events"]][:2] == ["submitted", "claimed"]
    assert (await status(checkout))["restarts"] == 1
