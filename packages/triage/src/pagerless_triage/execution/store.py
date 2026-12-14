"""Durable state for approved actions, in Postgres.

Three tables (created by ``migrate``):

- ``action_runs``: one row per approved action. Holds the plan, the status, and the
  **lease**: which worker owns the run (``lease_owner``) until when (``lease_until``), and a
  **fence** number that goes up by one every time a worker claims the run.
- ``action_steps``: one row per plan step: status, attempts, saved result, and its
  compensation's status. The idempotency key is fixed here when the run is created.
- ``action_events``: an append-only log (claims, step starts and ends, retries, undo).

How a crash is survived:

1. A worker **claims** a run with ``UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP
   LOCKED)``: two workers never get the same run, and neither waits on the other's lock.
2. While it works it **renews the lease**. If it dies, the lease runs out and another
   worker claims the run (fence + 1), reads the saved step results, and carries on from the
   first step that isn't ``done``.
3. Every write a worker makes checks its fence in the same statement
   (``WHERE id = ? AND fence = ?``). A worker that was only paused (a long GC, a frozen VM)
   and wakes after losing the lease finds the fence moved, gets ``LeaseLostError``, and
   stops: it can't overwrite the new owner's progress. This is optimistic concurrency with
   the fence as the version number.
4. A step that was ``started`` but not ``done`` may or may not have reached the target. The
   new owner sends it again with the same idempotency key, and the target replays its
   saved answer instead of applying it twice.

Lease times use the database clock (``now()``), so workers' clocks don't need to agree.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Self

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from pagerless_triage.agent_types import ActionProposal
from pagerless_triage.execution.plans import Plan

RunStatus = Literal["pending", "running", "compensating", "succeeded", "compensated", "failed"]
StepStatus = Literal["pending", "started", "done", "failed"]
UndoStatus = Literal["started", "done", "failed"]
TERMINAL: frozenset[str] = frozenset({"succeeded", "compensated", "failed"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS action_runs (
    id              text PRIMARY KEY,
    submission_key  text NOT NULL UNIQUE,
    incident_id     text NOT NULL,
    proposal        jsonb NOT NULL,
    plan            jsonb NOT NULL,
    approved_by     text NOT NULL,
    status          text NOT NULL DEFAULT 'pending' CHECK (status IN
                        ('pending','running','compensating','succeeded','compensated','failed')),
    error           text,
    lease_owner     text,
    lease_until     timestamptz,
    fence           bigint NOT NULL DEFAULT 0,
    claims          integer NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
CREATE INDEX IF NOT EXISTS action_runs_open ON action_runs (created_at)
    WHERE status IN ('pending','running','compensating');

CREATE TABLE IF NOT EXISTS action_steps (
    run_id          text NOT NULL REFERENCES action_runs(id) ON DELETE CASCADE,
    idx             integer NOT NULL,
    name            text NOT NULL,
    kind            text NOT NULL,
    idempotency_key text NOT NULL UNIQUE,
    status          text NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending','started','done','failed')),
    attempts        integer NOT NULL DEFAULT 0,
    result          jsonb,
    error           text,
    undo_status     text CHECK (undo_status IN ('started','done','failed')),
    undo_attempts   integer NOT NULL DEFAULT 0,
    undo_result     jsonb,
    started_at      timestamptz,
    finished_at     timestamptz,
    PRIMARY KEY (run_id, idx)
);

CREATE TABLE IF NOT EXISTS action_events (
    id      bigserial PRIMARY KEY,
    run_id  text NOT NULL,
    ts      timestamptz NOT NULL DEFAULT now(),
    worker  text,
    fence   bigint,
    event   text NOT NULL,
    detail  jsonb
);
CREATE INDEX IF NOT EXISTS action_events_run ON action_events (run_id, id);
"""


class LeaseLostError(Exception):
    """Another worker claimed the run (the fence moved). Stop without writing."""


@dataclass(frozen=True)
class Lease:
    run_id: str
    worker: str
    fence: int


class StepView(BaseModel):
    idx: int
    name: str
    kind: str
    idempotency_key: str
    status: StepStatus
    attempts: int
    result: dict[str, Any] | None
    error: str | None
    undo_status: UndoStatus | None
    undo_attempts: int
    undo_result: dict[str, Any] | None


class RunView(BaseModel):
    id: str
    incident_id: str
    status: RunStatus
    error: str | None
    plan: Plan
    approved_by: str
    lease_owner: str | None
    fence: int
    claims: int
    """How many times a worker took the run: more than 1 means it was recovered."""
    created_at: datetime
    finished_at: datetime | None
    steps: list[StepView]


@dataclass(frozen=True)
class Claim:
    lease: Lease
    run: RunView


def submission_key(incident_id: str, index: int, proposal: ActionProposal) -> str:
    """Same incident + same proposal + same position = same run, however often it's sent."""
    raw = json.dumps([incident_id, index, proposal.model_dump(mode="json")], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def step_key(run_id: str, idx: int, name: str) -> str:
    return f"{run_id}:{idx}:{name}"


def undo_key(key: str) -> str:
    return f"{key}:undo"


class ActionStore:
    """Async Postgres access. One connection, used by one task at a time (``_lock``)."""

    def __init__(self, conn: psycopg.AsyncConnection[dict[str, Any]], schema: str) -> None:
        self._conn = conn
        self._schema = schema
        self._lock = asyncio.Lock()

    @classmethod
    async def connect(cls, dsn: str, schema: str = "pagerless_actions") -> Self:
        conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row)
        await conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        await conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        return cls(conn, schema)

    async def close(self) -> None:
        await self._conn.close()

    async def migrate(self) -> None:
        async with self._lock, self._conn.transaction():
            # Two processes migrating at once would race on CREATE TABLE; serialize them.
            await self._conn.execute("SELECT pg_advisory_xact_lock(724001)")
            await self._conn.execute(SCHEMA_SQL)

    # --- Submitting ---------------------------------------------------------------------

    async def submit(
        self,
        *,
        incident_id: str,
        index: int,
        proposal: ActionProposal,
        plan: Plan,
        approved_by: str,
    ) -> tuple[str, bool]:
        """Create the run and its steps. Returns (run id, created). Sending the same
        approval twice returns the first run (``submission_key`` is unique)."""
        key = submission_key(incident_id, index, proposal)
        run_id = f"act-{key[:12]}"
        async with self._lock, self._conn.transaction():
            cur = await self._conn.execute(
                """INSERT INTO action_runs (id, submission_key, incident_id, proposal, plan,
                       approved_by)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (submission_key) DO NOTHING RETURNING id""",
                (
                    run_id,
                    key,
                    incident_id,
                    Jsonb(proposal.model_dump(mode="json")),
                    Jsonb(plan.model_dump(mode="json")),
                    approved_by,
                ),
            )
            if await cur.fetchone() is None:
                return run_id, False
            async with self._conn.cursor() as c:
                await c.executemany(
                    """INSERT INTO action_steps (run_id, idx, name, kind, idempotency_key)
                       VALUES (%s, %s, %s, %s, %s)""",
                    [
                        (run_id, i, s.name, s.kind, step_key(run_id, i, s.name))
                        for i, s in enumerate(plan.steps)
                    ],
                )
            await self._event(run_id, None, None, "submitted", {"approved_by": approved_by})
        return run_id, True

    # --- Claiming and the lease ---------------------------------------------------------

    async def claim(self, worker: str, lease_s: float) -> Claim | None:
        """Take the oldest open run whose lease is free or expired, or None."""
        async with self._lock, self._conn.transaction():
            cur = await self._conn.execute(
                """UPDATE action_runs SET
                       lease_owner = %(w)s,
                       lease_until = now() + make_interval(secs => %(lease)s),
                       fence = fence + 1,
                       claims = claims + 1,
                       status = CASE WHEN status = 'pending' THEN 'running' ELSE status END,
                       updated_at = now()
                   WHERE id = (
                       SELECT id FROM action_runs
                       WHERE status IN ('pending', 'running', 'compensating')
                         AND (lease_until IS NULL OR lease_until < now())
                       ORDER BY created_at
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1)
                   RETURNING id, fence, claims""",
                {"w": worker, "lease": lease_s},
            )
            row = await cur.fetchone()
            if row is None:
                return None
            lease = Lease(run_id=row["id"], worker=worker, fence=row["fence"])
            await self._event(
                lease.run_id, worker, lease.fence, "claimed", {"claims": row["claims"]}
            )
            run = await self._get(lease.run_id)
        assert run is not None
        return Claim(lease=lease, run=run)

    async def _fenced(self, lease: Lease, lease_s: float | None) -> None:
        """Inside a transaction: lock our run row if we still own it, renewing the lease."""
        cur = await self._conn.execute(
            """UPDATE action_runs SET updated_at = now(),
                   lease_until = CASE WHEN %(lease)s::float8 IS NULL THEN lease_until
                                 ELSE now() + make_interval(secs => %(lease)s) END
               WHERE id = %(id)s AND fence = %(fence)s AND lease_owner = %(w)s
               RETURNING id""",
            {"id": lease.run_id, "fence": lease.fence, "w": lease.worker, "lease": lease_s},
        )
        if await cur.fetchone() is None:
            raise LeaseLostError(f"{lease.run_id}: fence {lease.fence} is no longer current")

    async def heartbeat(self, lease: Lease, lease_s: float) -> bool:
        """Renew the lease. False if another worker has taken the run."""
        try:
            async with self._lock, self._conn.transaction():
                await self._fenced(lease, lease_s)
        except LeaseLostError:
            return False
        return True

    async def release(self, lease: Lease) -> None:
        """Give the run back now (graceful shutdown), instead of waiting for expiry."""
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, None)
            await self._conn.execute(
                "UPDATE action_runs SET lease_owner = NULL, lease_until = NULL WHERE id = %s",
                (lease.run_id,),
            )
            await self._event(lease.run_id, lease.worker, lease.fence, "released", None)

    # --- Step progress (every write is fenced) -------------------------------------------

    async def step_started(self, lease: Lease, idx: int, lease_s: float) -> int:
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, lease_s)
            cur = await self._conn.execute(
                """UPDATE action_steps SET status = 'started', attempts = attempts + 1,
                       started_at = coalesce(started_at, now())
                   WHERE run_id = %s AND idx = %s RETURNING attempts""",
                (lease.run_id, idx),
            )
            row = await cur.fetchone()
            assert row is not None
            await self._event(lease.run_id, lease.worker, lease.fence, "step_started", {"idx": idx})
            return int(row["attempts"])

    async def step_done(
        self, lease: Lease, idx: int, result: dict[str, Any], lease_s: float
    ) -> None:
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, lease_s)
            await self._conn.execute(
                """UPDATE action_steps SET status = 'done', result = %s, error = NULL,
                       finished_at = now()
                   WHERE run_id = %s AND idx = %s""",
                (Jsonb(result), lease.run_id, idx),
            )
            replayed = bool(result.get("replayed"))
            detail = {"idx": idx, "replayed": replayed}
            await self._event(lease.run_id, lease.worker, lease.fence, "step_done", detail)

    async def step_failed(self, lease: Lease, idx: int, error: str) -> None:
        """Mark the step failed and the run ``compensating``, in one transaction."""
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, None)
            await self._conn.execute(
                """UPDATE action_steps SET status = 'failed', error = %s, finished_at = now()
                   WHERE run_id = %s AND idx = %s""",
                (error[:2000], lease.run_id, idx),
            )
            await self._conn.execute(
                "UPDATE action_runs SET status = 'compensating', error = %s WHERE id = %s",
                (error[:2000], lease.run_id),
            )
            await self._event(
                lease.run_id, lease.worker, lease.fence, "step_failed", {"idx": idx, "error": error}
            )

    async def undo_started(self, lease: Lease, idx: int, lease_s: float) -> None:
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, lease_s)
            await self._conn.execute(
                """UPDATE action_steps SET undo_status = 'started',
                       undo_attempts = undo_attempts + 1
                   WHERE run_id = %s AND idx = %s""",
                (lease.run_id, idx),
            )
            await self._event(lease.run_id, lease.worker, lease.fence, "undo_started", {"idx": idx})

    async def undo_finished(
        self, lease: Lease, idx: int, ok: bool, result: dict[str, Any], lease_s: float
    ) -> None:
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, lease_s)
            await self._conn.execute(
                """UPDATE action_steps SET undo_status = %s, undo_result = %s
                   WHERE run_id = %s AND idx = %s""",
                ("done" if ok else "failed", Jsonb(result), lease.run_id, idx),
            )
            event = "undo_done" if ok else "undo_failed"
            await self._event(lease.run_id, lease.worker, lease.fence, event, {"idx": idx})

    async def finish(self, lease: Lease, status: RunStatus, error: str | None = None) -> None:
        assert status in TERMINAL
        async with self._lock, self._conn.transaction():
            await self._fenced(lease, None)
            await self._conn.execute(
                """UPDATE action_runs SET status = %s, error = coalesce(%s, error),
                       finished_at = now(), lease_owner = NULL, lease_until = NULL
                   WHERE id = %s""",
                (status, error, lease.run_id),
            )
            await self._event(lease.run_id, lease.worker, lease.fence, status, {"error": error})

    async def note(self, lease: Lease, event: str, detail: dict[str, Any]) -> None:
        """Log an event (e.g. a retry). Not fenced: it records, it doesn't decide."""
        async with self._lock, self._conn.transaction():
            await self._event(lease.run_id, lease.worker, lease.fence, event, detail)

    # --- Reading ------------------------------------------------------------------------

    async def get(self, run_id: str) -> RunView | None:
        async with self._lock:
            return await self._get(run_id)

    async def list_runs(self, limit: int = 50, incident_id: str | None = None) -> list[RunView]:
        async with self._lock:
            cur = await self._conn.execute(
                """SELECT id FROM action_runs WHERE %(inc)s::text IS NULL OR incident_id = %(inc)s
                   ORDER BY created_at DESC LIMIT %(n)s""",
                {"inc": incident_id, "n": limit},
            )
            ids = [r["id"] for r in await cur.fetchall()]
            out = [await self._get(i) for i in ids]
        return [r for r in out if r is not None]

    async def events(self, run_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            cur = await self._conn.execute(
                """SELECT ts, worker, fence, event, detail FROM action_events
                   WHERE run_id = %s ORDER BY id""",
                (run_id,),
            )
            return list(await cur.fetchall())

    async def _get(self, run_id: str) -> RunView | None:
        cur = await self._conn.execute("SELECT * FROM action_runs WHERE id = %s", (run_id,))
        run = await cur.fetchone()
        if run is None:
            return None
        cur = await self._conn.execute(
            "SELECT * FROM action_steps WHERE run_id = %s ORDER BY idx", (run_id,)
        )
        steps = [StepView.model_validate(s) for s in await cur.fetchall()]
        return RunView.model_validate({**run, "steps": steps})

    async def _event(
        self,
        run_id: str,
        worker: str | None,
        fence: int | None,
        event: str,
        detail: dict[str, Any] | None,
    ) -> None:
        await self._conn.execute(
            """INSERT INTO action_events (run_id, worker, fence, event, detail)
               VALUES (%s, %s, %s, %s, %s)""",
            (run_id, worker, fence, event, Jsonb(detail) if detail is not None else None),
        )
