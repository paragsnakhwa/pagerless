"""Turn an approved ``ActionProposal`` into a saga: an ordered list of steps.

A plan is data, written to Postgres when the action is approved, so a worker that picks it
up after a crash runs exactly the plan that was approved. Steps name an operation
(``ops.py``) and its arguments. An argument may point at an earlier step's saved result
(``{"$ref": "snapshot.replicas", "add": 1}``), so a value read before a change (the config
version, the replica count) is read once, saved, and reused by the undo step. Re-reading it
after a crash would read the changed value and "undo" to the wrong state.

Step kinds:

- ``read``: no side effect (snapshot state, resolve a target).
- ``mutate``: a change on the target, sent with an idempotency key. If it has ``undo``,
  the saga runs that when a later step fails.
- ``verify``: polls until the target looks right or its deadline passes. A failed verify
  fails the run, and the saga undoes the steps before it.

| Action | Steps (undo in brackets) |
|---|---|
| rollback_deploy | snapshot, resolve, freeze [unfreeze], set_config [set_config(old)], |
|  | verify, unfreeze |
| restart_pod | snapshot, restart, verify ready |
| terminate_transaction | snapshot, terminate, verify ready |
| scale_up | snapshot, scale(+1) [scale(snapshot)], verify replicas |
| escalate | page |

A restart or an ended transaction can't be undone; the saga records that and stops there.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pagerless_triage.agent_types import ActionKind, ActionProposal

StepKind = Literal["read", "mutate", "verify"]
Op = Literal[
    "read_status",
    "resolve_rollback",
    "set_config",
    "freeze",
    "restart",
    "terminate_transaction",
    "scale",
    "page",
    "verify",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Undo(_Frozen):
    op: Op
    args: dict[str, Any] = Field(default_factory=dict)


class Step(_Frozen):
    name: str = Field(pattern=r"^[a-z_]+$")
    kind: StepKind
    op: Op
    args: dict[str, Any] = Field(default_factory=dict)
    undo: Undo | None = None


class Plan(_Frozen):
    action: ActionKind
    service: str
    target: str
    steps: tuple[Step, ...]

    def step(self, name: str) -> Step:
        for s in self.steps:
            if s.name == name:
                return s
        raise KeyError(name)


class PlanError(ValueError):
    """The proposal can't become a plan (e.g. unknown action kind)."""


def ref(path: str, add: int = 0) -> dict[str, Any]:
    """An argument read from an earlier step's saved result: ``"<step>.<field>"``."""
    out: dict[str, Any] = {"$ref": path}
    if add:
        out["add"] = add
    return out


def resolve_args(args: dict[str, Any], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Replace ``$ref`` values with earlier steps' results. Raises KeyError if missing."""
    out: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, dict) and "$ref" in v:
            step, _, field_name = str(v["$ref"]).partition(".")
            value = results[step][field_name]
            if "add" in v:
                value = int(value) + int(v["add"])
            out[k] = value
        elif isinstance(v, dict):
            out[k] = resolve_args(v, results)
        else:
            out[k] = v
    return out


def build_plan(proposal: ActionProposal, service: str) -> Plan:
    """The saga for one approved proposal against ``service``."""
    s = service
    snapshot = Step(name="snapshot", kind="read", op="read_status", args={"service": s})
    kind = proposal.kind
    steps: list[Step]
    if kind is ActionKind.ROLLBACK_DEPLOY:
        steps = [
            snapshot,
            Step(
                name="resolve",
                kind="read",
                op="resolve_rollback",
                args={"service": s, "deploy": proposal.target},
            ),
            Step(
                name="freeze",
                kind="mutate",
                op="freeze",
                args={"service": s, "frozen": True},
                undo=Undo(op="freeze", args={"service": s, "frozen": False}),
            ),
            Step(
                name="set_config",
                kind="mutate",
                op="set_config",
                args={
                    "service": s,
                    "version": ref("resolve.to_version"),
                    "reason": f"rollback of {proposal.target} (Pagerless Triage)",
                },
                undo=Undo(
                    op="set_config",
                    args={
                        "service": s,
                        "version": ref("snapshot.config_version"),
                        "reason": f"undo rollback of {proposal.target} (Pagerless Triage)",
                    },
                ),
            ),
            Step(
                name="verify",
                kind="verify",
                op="verify",
                args={"service": s, "expect": {"config_version": ref("resolve.to_version")}},
            ),
            Step(name="unfreeze", kind="mutate", op="freeze", args={"service": s, "frozen": False}),
        ]
    elif kind is ActionKind.RESTART_POD:
        steps = [
            snapshot,
            Step(name="restart", kind="mutate", op="restart", args={"service": s}),
            Step(name="verify", kind="verify", op="verify", args={"service": s, "expect": {}}),
        ]
    elif kind is ActionKind.TERMINATE_TRANSACTION:
        steps = [
            snapshot,
            Step(name="terminate", kind="mutate", op="terminate_transaction", args={"service": s}),
            Step(name="verify", kind="verify", op="verify", args={"service": s, "expect": {}}),
        ]
    elif kind is ActionKind.SCALE_UP:
        steps = [
            snapshot,
            Step(
                name="scale",
                kind="mutate",
                op="scale",
                args={"service": s, "replicas": ref("snapshot.replicas", add=1)},
                undo=Undo(op="scale", args={"service": s, "replicas": ref("snapshot.replicas")}),
            ),
            Step(
                name="verify",
                kind="verify",
                op="verify",
                args={
                    "service": s,
                    "expect": {"replicas": ref("snapshot.replicas", add=1)},
                    "ready": False,  # more replicas don't fix a stuck pool; just check they exist
                },
            ),
        ]
    elif kind is ActionKind.ESCALATE:
        steps = [
            Step(
                name="page",
                kind="mutate",
                op="page",
                args={"service": s, "summary": f"{proposal.target}: {proposal.reason}"[:500]},
            )
        ]
    else:  # pragma: no cover - every ActionKind is handled above
        raise PlanError(f"no plan for {kind}")
    return Plan(action=kind, service=s, target=proposal.target, steps=tuple(steps))
