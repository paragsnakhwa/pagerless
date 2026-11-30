"""The Triage agent's interface. The LangGraph implementation comes next (needs a model key).

The agent takes an ``Incident``, investigates with the MCP tools, and returns a diagnosis
plus typed action proposals. Proposals are data: nothing here can execute them. A human
approves or rejects each one, and approved actions are only simulated.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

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


class TriageResult(_Frozen):
    incident: Incident
    diagnosis: Diagnosis
    proposals: tuple[ActionProposal, ...]
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)


class TriageAgent(Protocol):
    async def investigate(self, incident: Incident) -> TriageResult: ...
