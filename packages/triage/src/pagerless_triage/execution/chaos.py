"""Chaos test: kill workers mid-action and count duplicate side effects.

Real processes, nothing mocked: a throwaway Postgres, the checkout demo service
(``pagerless-demo serve``, each mutation slowed to ``--admin-delay-ms`` so kills land while a
request is in flight), and worker processes (``pagerless-triage worker``).

One trial:

1. Reset the demo and set up the action's precondition (bad config for a rollback, the
   stuck transaction for a restart or terminate).
2. Queue one approved action. Start worker A and wait until it claims the run, then start
   standby worker B (a fleet of two).
3. Hurt A:
   - ``random``: ``kill -9`` after a random delay within the run's usual duration.
   - ``crash-points``: A exits by itself at a named point of a named step (before the call,
     after the call but before saving the result, after saving): every point of every
     mutating step, once each.
   - ``zombie``: ``kill -STOP`` (A is frozen, not dead), wait for B to take over and
     finish, then ``kill -CONT``. A wakes holding a stale lease and must not write.
4. Wait for the run to end. Read the demo's effects ledger for that run.

Counted: **duplicates** (a step applied more than once on the demo), **wrong outcomes**
(run not succeeded, or demo state not what the action should leave), **recovery time**
(kill to run finished) and **takeover time** (kill to B's claim). ``--no-keys`` runs the
same trials with idempotency keys off: the baseline that shows what the keys prevent.

    pagerless-triage chaos --trials 100 --out packages/triage/results/chaos.json
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

from pagerless_triage.agent_types import ActionKind, ActionProposal
from pagerless_triage.execution import ActionQueue
from pagerless_triage.execution.pg import temporary_postgres
from pagerless_triage.execution.plans import build_plan
from pagerless_triage.execution.store import TERMINAL, ActionStore

Mode = Literal["random", "crash-points", "zombie"]
KINDS = (
    ActionKind.ROLLBACK_DEPLOY,
    ActionKind.RESTART_POD,
    ActionKind.TERMINATE_TRANSACTION,
    ActionKind.SCALE_UP,
    ActionKind.ESCALATE,
)


@dataclass
class Trial:
    mode: str
    keys: bool
    action: str
    run_id: str
    hurt: str
    """What was done to worker A, e.g. ``kill -9 at 0.41s`` or ``exit after_call:restart``."""
    killed_mid_run: bool
    """False if A had already finished the run when the kill landed."""
    status: str
    duplicates: int
    duplicate_steps: list[str]
    state_ok: bool
    recovery_s: float | None
    takeover_s: float | None
    claims: int
    stale_writes_blocked: bool | None = None
    """Zombie mode: did the woken worker hit a fence (``lost the lease``) and stop."""
    note: str = ""


@dataclass
class Summary:
    mode: str
    keys: bool
    trials: int
    killed_mid_run: int
    duplicates: int
    runs_with_duplicates: int
    wrong_outcomes: int
    recovery_p50_s: float | None
    recovery_p95_s: float | None
    takeover_p50_s: float | None
    by_action: dict[str, int] = field(default_factory=dict)


@dataclass
class Env:
    dsn: str
    schema: str
    checkout_url: str
    lease_s: float
    logs: Path


def _pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, round(q * (len(xs) - 1)))], 2)


def summarize(trials: list[Trial]) -> Summary:
    rec = [t.recovery_s for t in trials if t.recovery_s is not None and t.killed_mid_run]
    take = [t.takeover_s for t in trials if t.takeover_s is not None and t.killed_mid_run]
    return Summary(
        mode=trials[0].mode,
        keys=trials[0].keys,
        trials=len(trials),
        killed_mid_run=sum(t.killed_mid_run for t in trials),
        duplicates=sum(t.duplicates for t in trials),
        runs_with_duplicates=sum(t.duplicates > 0 for t in trials),
        wrong_outcomes=sum(not t.state_ok for t in trials),
        recovery_p50_s=_pct(rec, 0.5),
        recovery_p95_s=_pct(rec, 0.95),
        takeover_p50_s=_pct(take, 0.5),
        by_action=dict(Counter(t.action for t in trials)),
    )


# --- Processes -----------------------------------------------------------------------------


def _spawn(args: list[str], log: Path) -> subprocess.Popen[bytes]:
    out = log.open("ab")
    return subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT)


@contextmanager
def demo_service(port: int, admin_delay_ms: int, logs: Path) -> Iterator[str]:
    proc = _spawn(
        [
            sys.executable,
            "-m",
            "pagerless_demo",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--traffic-rps",
            "2",
            "--admin-delay-ms",
            str(admin_delay_ms),
        ],
        logs / "demo.log",
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("demo service did not start; see demo.log")
        yield url
    finally:
        proc.terminate()
        proc.wait(10)


def start_worker(
    env: Env, name: str, keys: bool, crash_at: str | None = None
) -> subprocess.Popen[bytes]:
    args = [
        sys.executable,
        "-m",
        "pagerless_triage",
        "worker",
        "--dsn",
        env.dsn,
        "--schema",
        env.schema,
        "--service",
        f"checkout={env.checkout_url}",
        "--lease-s",
        str(env.lease_s),
        "--poll-s",
        "0.1",
    ]
    if not keys:
        args.append("--no-idempotency-keys")
    if crash_at:
        args += ["--crash-at", crash_at]
    return _spawn(args, env.logs / f"{name}.log")


def _stop(p: subprocess.Popen[bytes]) -> None:
    if p.poll() is None:
        p.send_signal(signal.SIGCONT)
        p.kill()
    p.wait(10)


# --- One trial -----------------------------------------------------------------------------


async def prepare(c: httpx.AsyncClient, kind: ActionKind) -> tuple[ActionProposal, dict[str, Any]]:
    """Reset the demo, set the precondition, return the proposal and the state before."""
    await c.delete("/admin/faults")
    await c.post("/admin/freeze", json={"frozen": False})
    target = "checkout-7d9f8b6c5-x2x4p"
    if kind is ActionKind.ROLLBACK_DEPLOY:
        (await c.post("/admin/faults/bad-config")).raise_for_status()
        target = (await c.get("/admin/deploys")).json()[-1]["id"]
    elif kind in (ActionKind.RESTART_POD, ActionKind.TERMINATE_TRANSACTION):
        await c.post("/admin/faults/pool")
    elif kind is ActionKind.SCALE_UP:
        await c.post("/admin/scale", json={"replicas": 1})
    elif kind is ActionKind.ESCALATE:
        target = "on-call"
    await asyncio.sleep(0.05)
    before = (await c.get("/admin/status")).json()
    return ActionProposal(kind=kind, target=target, reason="chaos trial"), before


async def check_state(c: httpx.AsyncClient, kind: ActionKind, before: dict[str, Any]) -> bool:
    s = (await c.get("/admin/status")).json()
    if kind is ActionKind.ROLLBACK_DEPLOY:
        return bool(s["config_version"] == "v1" and not s["deploy_freeze"])
    if kind in (ActionKind.RESTART_POD, ActionKind.TERMINATE_TRANSACTION):
        return bool(s["ready"])
    if kind is ActionKind.SCALE_UP:
        return bool(s["replicas"] == before["replicas"] + 1)
    return True


async def _wait_for(store: ActionStore, run_id: str, pred: Any, timeout_s: float) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        run = await store.get(run_id)
        if run is not None and pred(run):
            return run
        await asyncio.sleep(0.02)
    return None


async def _claim_times(store: ActionStore, run_id: str) -> list[float]:
    return [e["ts"].timestamp() for e in await store.events(run_id) if e["event"] == "claimed"]


async def run_trial(
    env: Env,
    store: ActionStore,
    c: httpx.AsyncClient,
    n: int,
    kind: ActionKind,
    mode: Mode,
    keys: bool,
    rng: random.Random,
    crash_at: str | None = None,
    window_s: float = 1.5,
) -> Trial:
    proposal, before = await prepare(c, kind)
    run_id = await ActionQueue(store).submit(f"chaos-{env.schema}-{n}", 0, proposal, "checkout")
    a = start_worker(env, f"w{n}a", keys, crash_at if mode == "crash-points" else None)
    b: subprocess.Popen[bytes] | None = None
    note, hurt = "", ""
    killed_mid_run = True
    stale_blocked: bool | None = None
    try:
        claimed = await _wait_for(store, run_id, lambda r: r.claims >= 1, 20)
        if claimed is None:
            raise RuntimeError(f"worker A never claimed {run_id}; see w{n}a.log")
        b = start_worker(env, f"w{n}b", keys)
        if mode == "random":
            delay = rng.uniform(0.0, window_s)
            await asyncio.sleep(delay)
            a.kill()
            hurt = f"kill -9 at +{delay:.2f}s"
        elif mode == "crash-points":
            hurt = f"exit at {crash_at}"
            while a.poll() is None:
                run = await store.get(run_id)
                if run is not None and run.status in TERMINAL:
                    break  # the crash point was never reached (e.g. step not in this plan)
                await asyncio.sleep(0.01)
        else:  # zombie
            delay = rng.uniform(0.0, window_s)
            await asyncio.sleep(delay)
            a.send_signal(signal.SIGSTOP)
            hurt = f"kill -STOP at +{delay:.2f}s, -CONT after takeover"
        kill_t = time.time()
        a_done = a.poll() is not None
        run_now = await store.get(run_id)
        if run_now is not None and run_now.status in TERMINAL and run_now.claims == 1:
            killed_mid_run = False
            if not a_done and mode == "crash-points":
                note = "crash point not reached"
        run = await _wait_for(store, run_id, lambda r: r.status in TERMINAL, 60)
        if mode == "zombie":
            a.send_signal(signal.SIGCONT)
            await asyncio.sleep(max(1.0, env.lease_s / 2))
            log_text = (env.logs / f"w{n}a.log").read_text(errors="replace")
            stale_blocked = (
                "lost the lease" in log_text or "lease renewal failed" in log_text
            ) or not killed_mid_run
        if run is None:
            raise RuntimeError(f"{run_id} did not finish; see w{n}b.log")
        claims = await _claim_times(store, run_id)
        finished = run.finished_at.timestamp() if run.finished_at else None
        recovery = round(finished - kill_t, 3) if finished and killed_mid_run else None
        takeover = round(claims[1] - kill_t, 3) if len(claims) > 1 else None
    finally:
        _stop(a)
        if b is not None:
            _stop(b)
    effects = (await c.get("/admin/effects", params={"run": run_id})).json()
    per_step = Counter(e["step"] for e in effects)
    dup_steps = sorted(s for s, k in per_step.items() if k > 1)
    state_ok = run.status == "succeeded" and await check_state(c, kind, before)
    return Trial(
        mode=mode,
        keys=keys,
        action=kind.value,
        run_id=run_id,
        hurt=hurt,
        killed_mid_run=killed_mid_run,
        status=run.status,
        duplicates=sum(k - 1 for k in per_step.values() if k > 1),
        duplicate_steps=dup_steps,
        state_ok=state_ok,
        recovery_s=recovery,
        takeover_s=takeover,
        claims=run.claims,
        stale_writes_blocked=stale_blocked,
        note=note,
    )


def kill_windows(admin_delay_ms: int) -> dict[ActionKind, float]:
    """How long after the claim a random kill may land: about the action's own run time
    (its mutations at ``admin_delay_ms`` each, plus reads), so most kills hit it mid-run."""
    out = {}
    for kind in KINDS:
        plan = build_plan(ActionProposal(kind=kind, target="x", reason="r"), "checkout")
        mutations = sum(s.kind == "mutate" for s in plan.steps)
        out[kind] = round(mutations * admin_delay_ms / 1000 + 0.1, 3)
    return out


def crash_specs() -> list[tuple[ActionKind, str]]:
    """Every (action, point:step) for the mutating steps of every plan."""
    out = []
    for kind in KINDS:
        plan = build_plan(ActionProposal(kind=kind, target="x", reason="r"), "checkout")
        for step in plan.steps:
            if step.kind == "mutate":
                for point in ("before_call", "after_call", "after_record"):
                    out.append((kind, f"{point}:{step.name}"))
    return out


async def run_suite(
    env: Env, mode: Mode, keys: bool, trials: int, seed: int, window_s: dict[ActionKind, float]
) -> list[Trial]:
    rng = random.Random(seed)
    store = await ActionStore.connect(env.dsn, env.schema)
    await store.migrate()
    out: list[Trial] = []
    try:
        async with httpx.AsyncClient(base_url=env.checkout_url, timeout=10) as c:
            jobs: list[tuple[ActionKind, str | None]]
            if mode == "crash-points":
                jobs = [(k, spec) for k, spec in crash_specs()]
            else:
                jobs = [(KINDS[i % len(KINDS)], None) for i in range(trials)]
            for n, (kind, spec) in enumerate(jobs):
                t = await run_trial(
                    env, store, c, len(out), kind, mode, keys, rng, spec, window_s[kind]
                )
                out.append(t)
                flag = f"DUP {t.duplicate_steps}" if t.duplicates else "ok"
                print(
                    f"[{mode}{'' if keys else ' no-keys'}] {n + 1}/{len(jobs)} {t.action:22} "
                    f"{t.hurt:34} {t.status:11} recovery={t.recovery_s} {flag}"
                    f"{'' if t.state_ok else ' WRONG-STATE'}",
                    flush=True,
                )
    finally:
        await store.close()
    return out


def markdown(summaries: list[Summary]) -> str:
    rows = [
        "| Mode | Idempotency keys | Trials | Killed mid-run | Duplicate side effects "
        "| Runs with a duplicate | Wrong outcome | Recovery p50 / p95 (s) | Takeover p50 (s) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in summaries:
        rows.append(
            f"| {s.mode} | {'on' if s.keys else 'off'} | {s.trials} | {s.killed_mid_run} "
            f"| {s.duplicates} | {s.runs_with_duplicates} | {s.wrong_outcomes} "
            f"| {s.recovery_p50_s} / {s.recovery_p95_s} | {s.takeover_p50_s} |"
        )
    return "\n".join(rows)


def main(
    trials: int,
    control_trials: int,
    zombie_trials: int,
    lease_s: float,
    admin_delay_ms: int,
    dsn: str | None,
    out: Path | None,
    seed: int,
    logs: Path,
    port: int = 18765,
) -> int:
    logs.mkdir(parents=True, exist_ok=True)
    window_s = kill_windows(admin_delay_ms)
    t0 = time.time()
    with ExitStack() as stack:
        the_dsn = dsn or stack.enter_context(temporary_postgres(port=54333))
        url = stack.enter_context(demo_service(port, admin_delay_ms, logs))
        all_trials: list[Trial] = []
        summaries: list[Summary] = []
        plan: list[tuple[Mode, bool, int]] = [
            ("crash-points", True, 0),
            ("random", True, trials),
            ("zombie", True, zombie_trials),
            ("random", False, control_trials),
            ("crash-points", False, 0),
        ]
        for i, (mode, keys, n) in enumerate(plan):
            if mode != "crash-points" and n == 0:
                continue
            env = Env(the_dsn, f"chaos_{os.getpid()}_{i}", url, lease_s, logs)
            got = asyncio.run(run_suite(env, mode, keys, n, seed + i, window_s))
            all_trials += got
            summaries.append(summarize(got))
    table = markdown(summaries)
    print("\n" + table)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "config": {
                        "lease_s": lease_s,
                        "heartbeat_s": round(lease_s / 3, 2),
                        "admin_delay_ms": admin_delay_ms,
                        "random_kill_window_s": {k.value: v for k, v in window_s.items()},
                        "seed": seed,
                        "wall_s": round(time.time() - t0, 1),
                    },
                    "summary": [asdict(s) for s in summaries],
                    "trials": [asdict(t) for t in all_trials],
                },
                indent=1,
            )
            + "\n"
        )
    keyed = [s for s in summaries if s.keys]
    return 0 if all(s.duplicates == 0 and s.wrong_outcomes == 0 for s in keyed) else 1
