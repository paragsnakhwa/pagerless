"""The worker: claims approved action runs from Postgres and drives each saga to the end.

Per run::

    claim (fence + 1) ─▶ for each step not done:  started ─▶ call target ─▶ done
                              │ a step fails (permanent, or retries used up)
                              ▼
                         compensating ─▶ undo done mutations, newest first ─▶ compensated

A background task renews the lease every ``lease_s / 3``. If renewal fails (another worker
took the run), the run's task is cancelled at once. If the worker process dies, nothing
needs cleaning up: the lease expires and another worker carries on from the saved steps.

``crash`` is a test hook called at named points (``before_call``, ``after_call``,
``after_record``, ``before_undo``, ``after_undo``); the chaos harness makes it kill the
process there (``os._exit``), which is as abrupt as ``kill -9``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pagerless_triage.execution.ops import CallContext, Target
from pagerless_triage.execution.plans import Op, Step, resolve_args
from pagerless_triage.execution.retry import RetryPolicy, StepError, with_retries
from pagerless_triage.execution.store import (
    ActionStore,
    Claim,
    Lease,
    LeaseLostError,
    RunView,
    undo_key,
)

log = logging.getLogger("pagerless_triage.worker")

CrashHook = Callable[[str, Step], None]
CRASH_POINTS = ("before_call", "after_call", "after_record", "before_undo", "after_undo")


def default_worker_id() -> str:
    """Unique per process start: a restarted worker never reuses its old leases."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def crash_hook_from_spec(spec: str) -> CrashHook:
    """``after_call:restart`` -> exit at that point of that step (any step if no name)."""
    point, _, step_name = spec.partition(":")
    if point not in CRASH_POINTS:
        raise ValueError(f"crash point must be one of {CRASH_POINTS}, got {point!r}")

    def hook(at: str, step: Step) -> None:
        if at == point and (not step_name or step.name == step_name):
            os._exit(137)  # no cleanup, no lease release: like kill -9

    return hook


@dataclass
class WorkerStats:
    claimed: int = 0
    succeeded: int = 0
    compensated: int = 0
    failed: int = 0
    lease_lost: int = 0
    retries: int = 0
    replays: int = 0
    """Mutations the target answered from its idempotency store (a resend after a crash)."""


@dataclass
class Worker:
    store: ActionStore
    target: Target
    worker_id: str = field(default_factory=default_worker_id)
    lease_s: float = 5.0
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    crash: CrashHook | None = None
    rng: random.Random = field(default_factory=random.Random)
    stats: WorkerStats = field(default_factory=WorkerStats)

    async def run_forever(self, stop: asyncio.Event | None = None, poll_s: float = 0.5) -> None:
        stop = stop or asyncio.Event()
        log.info("worker %s started (lease %.1fs)", self.worker_id, self.lease_s)
        while not stop.is_set():
            ran = await self.run_once()
            if ran is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), poll_s)

    async def run_once(self) -> str | None:
        """Claim one run and drive it until it ends or the lease is lost. Returns its id."""
        claim = await self.store.claim(self.worker_id, self.lease_s)
        if claim is None:
            return None
        self.stats.claimed += 1
        lease = claim.lease
        log.info("claimed %s (fence %d, claim #%d)", lease.run_id, lease.fence, claim.run.claims)
        work = asyncio.create_task(self._drive(claim))
        beat = asyncio.create_task(self._heartbeat(lease, work))
        try:
            await work
        except LeaseLostError:
            self.stats.lease_lost += 1
            log.warning("lost the lease on %s; another worker owns it now", lease.run_id)
        except asyncio.CancelledError:
            if not work.cancelled():
                raise
            self.stats.lease_lost += 1
            log.warning("lease renewal failed on %s; stopped", lease.run_id)
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
        return lease.run_id

    async def _heartbeat(self, lease: Lease, work: asyncio.Task[None]) -> None:
        while not work.done():
            await asyncio.sleep(self.lease_s / 3)
            if not await self.store.heartbeat(lease, self.lease_s):
                work.cancel()
                return

    def _hit(self, point: str, step: Step) -> None:
        if self.crash is not None:
            self.crash(point, step)

    def _op(
        self, op: Op, args: dict[str, Any], ctx: CallContext
    ) -> Callable[[], Awaitable[dict[str, Any]]]:
        return lambda: self.target.run(op, args, ctx)

    async def _call(
        self, ctx: CallContext, fn: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        def on_retry(attempt: int, err: BaseException, wait: float) -> None:
            self.stats.retries += 1
            log.info("%s attempt %d failed (%s); retry in %.2fs", ctx.key, attempt, err, wait)

        result = await with_retries(fn, self.policy, self.rng, on_retry)
        if result.get("replayed"):
            self.stats.replays += 1
        return result

    async def _drive(self, claim: Claim) -> None:
        lease, run = claim.lease, claim.run
        plan = run.plan
        results: dict[str, dict[str, Any]] = {
            s.name: s.result for s in run.steps if s.status == "done" and s.result is not None
        }
        status = run.status
        failure: str | None = run.error

        if status == "running":
            for i, step in enumerate(plan.steps):
                row = run.steps[i]
                if row.status == "done":
                    continue
                await self.store.step_started(lease, i, self.lease_s)
                self._hit("before_call", step)
                ctx = CallContext(run_id=run.id, step=step.name, key=row.idempotency_key)
                try:
                    args = resolve_args(step.args, results)
                    result = await self._call(ctx, self._op(step.op, args, ctx))
                except (StepError, KeyError) as e:
                    failure = f"step {step.name} failed: {e}"
                    await self.store.step_failed(lease, i, failure)
                    status = "compensating"
                    break
                self._hit("after_call", step)
                await self.store.step_done(lease, i, result, self.lease_s)
                self._hit("after_record", step)
                results[step.name] = result
            else:
                await self.store.finish(lease, "succeeded")
                self.stats.succeeded += 1
                return

        # Compensating: undo finished mutations, newest first.
        latest = await self.store.get(run.id) if status != run.status else run
        assert latest is not None
        await self._compensate(lease, latest, results, failure)

    async def _compensate(
        self,
        lease: Lease,
        run: RunView,
        results: dict[str, dict[str, Any]],
        failure: str | None,
    ) -> None:
        plan = run.plan
        undone: list[str] = []
        irreversible: list[str] = []
        for i in reversed(range(len(plan.steps))):
            step, row = plan.steps[i], run.steps[i]
            if step.kind != "mutate" or row.status != "done":
                continue
            if step.undo is None:
                irreversible.append(step.name)
                continue
            if row.undo_status == "done":
                undone.append(step.name)
                continue
            await self.store.undo_started(lease, i, self.lease_s)
            self._hit("before_undo", step)
            undo = step.undo
            ctx = CallContext(
                run_id=run.id, step=f"{step.name}:undo", key=undo_key(row.idempotency_key)
            )
            try:
                args = resolve_args(undo.args, results)
                result = await self._call(ctx, self._op(undo.op, args, ctx))
            except (StepError, KeyError) as e:
                await self.store.undo_finished(lease, i, False, {"error": str(e)}, self.lease_s)
                msg = f"{failure}; undo of {step.name} failed: {e}. Needs a human."
                await self.store.finish(lease, "failed", msg)
                self.stats.failed += 1
                return
            self._hit("after_undo", step)
            await self.store.undo_finished(lease, i, True, result, self.lease_s)
            undone.append(step.name)
        note = failure or "a step failed"
        if irreversible:
            note += f"; can't be undone: {', '.join(irreversible)}"
        if undone:
            await self.store.finish(lease, "compensated", f"{note}; undone: {', '.join(undone)}")
            self.stats.compensated += 1
        else:
            await self.store.finish(lease, "failed", f"{note}; nothing to undo")
            self.stats.failed += 1
