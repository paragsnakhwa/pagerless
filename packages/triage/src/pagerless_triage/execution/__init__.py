"""Durable execution of approved actions: a Postgres-backed saga runner.

``ActionQueue.submit`` turns an approved proposal into a plan (plans.py) and stores it
(store.py); workers (worker.py) claim runs and execute them against the services' admin
APIs (ops.py) with idempotency keys, retries (retry.py) and compensating undo steps. See
ADR 0014 for why this is Postgres and not Temporal.
"""

from __future__ import annotations

from dataclasses import dataclass

from pagerless_triage.agent_types import ActionProposal
from pagerless_triage.execution.plans import build_plan
from pagerless_triage.execution.store import ActionStore


@dataclass
class ActionQueue:
    """What the agent's approval step calls: queue an approved action, get a run id."""

    store: ActionStore

    async def submit(
        self,
        incident_id: str,
        index: int,
        proposal: ActionProposal,
        service: str,
        approved_by: str = "human",
    ) -> str:
        run_id, _ = await self.store.submit(
            incident_id=incident_id,
            index=index,
            proposal=proposal,
            plan=build_plan(proposal, service),
            approved_by=approved_by,
        )
        return run_id
