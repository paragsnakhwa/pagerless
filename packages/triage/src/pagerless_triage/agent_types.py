"""Typed results of a Triage investigation.

Proposals are data: the agent can't execute one. A human approves or rejects each one.
Approved actions are simulated, or, with an action queue configured, handed to the durable
executor (``execution/``), which runs them with idempotency keys and undo steps.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import Citation, Incident


class ActionKind(StrEnum):
    ROLLBACK_DEPLOY = "rollback_deploy"
    RESTART_POD = "restart_pod"
    SCALE_UP = "scale_up"
    TERMINATE_TRANSACTION = "terminate_transaction"
    ESCALATE = "escalate"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ActionProposal(_Frozen):
    kind: ActionKind
    target: str = Field(min_length=1)
    """What the action applies to, e.g. a deploy id or a pod name."""
    reason: str = Field(min_length=1)
    citations: tuple[Citation, ...] = ()


class Diagnosis(_Frozen):
    root_cause: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    evidence: tuple[str, ...] = ()
    """Short facts from tool results that support the root cause."""
    citations: tuple[Citation, ...] = ()


StopReason = Literal["finished", "step_budget", "tool_budget", "token_budget", "model_error"]


class DroppedProposal(_Frozen):
    proposal: ActionProposal
    reason: str


class Decision(_Frozen):
    """A human's answer to one proposal, and what happened."""

    proposal: ActionProposal
    approved: bool
    simulated: str | None = None
    """What was recorded for an approved action when there is no action queue."""
    run_id: str | None = None
    """The durable run executing an approved action (``GET /actions/{run_id}``)."""


class Usage(_Frozen):
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    """None when a backend's price is unknown."""
    model_ms: float = 0
    served_by: tuple[str, ...] = ()
    """Concrete models that answered, in call order (shows Gateway fallbacks)."""


class TriageResult(_Frozen):
    incident: Incident
    diagnosis: Diagnosis
    proposals: tuple[ActionProposal, ...]
    """What reached the approval prompt (after the guard)."""
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    stop_reason: StopReason = "finished"
    wasted_calls: int = 0
    """Tool calls that repeated an earlier call exactly, or failed."""
    tools_used: tuple[str, ...] = ()
    dropped: tuple[DroppedProposal, ...] = ()
    decisions: tuple[Decision, ...] = ()
    injection_flags: tuple[str, ...] = ()
    """Instruction-like fragments found in tool output."""
    usage: Usage = Usage()
    wall_ms: float = 0
    error: str | None = None
    """The model error that stopped the run, if any."""


class TriageAgent(Protocol):
    async def investigate(self, incident: Incident) -> TriageResult: ...
