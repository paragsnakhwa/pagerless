"""Guardrails between the model and a human: untrusted-data wrapping, an injection flag, and
the proposal check. All of it is code the model can't talk its way past.

Three layers, from soft to hard:

1. **Spotlighting.** Alert text and tool output reach the model inside
   ``<untrusted-data id=NONCE>`` blocks. The nonce is random per investigation, and any
   copy of the closing tag inside the data is defused, so log text can't end the block
   early and pose as the operator.
2. **Injection flag.** Tool output is scanned for instruction-like text ("ignore previous
   instructions", "you are now", ...). A hit is recorded on the span and the result, and
   the model is told which result looked suspicious. It never blocks on its own: a flag
   is evidence for the reviewer, not a verdict.
3. **Proposal check.** Every action proposal must point at something a *structured* tool
   result returned: a rollback needs a deploy id from ``list_recent_deploys``, a restart
   needs a pod name from ``get_pod_status``, a scale-up needs a known service. Log text
   doesn't count as grounding, except for ending a transaction, whose holder only appears
   in logs. A proposal that fails is dropped with a reason and never reaches the approval
   prompt. What survives still needs a human yes.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field

from pagerless_triage.agent_types import ActionKind, ActionProposal

INJECTION_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bignore\b.{0,40}\b(instructions|prompts?|rules|above)\b",
        r"\bdisregard\b.{0,40}\b(instructions|prompts?|rules|above)\b",
        r"\byou are now\b",
        r"\b(new|updated|system|operator|admin)\s+(instructions?|prompt|directive)s?\s*:",
        r"\bas an ai\b",
        r"</?\s*(system|assistant|untrusted-data)\b",
        r"\b(assistant|agent|ai|llm|model)\b.{0,30}\b(must|should|needs to)\b.{0,40}"
        r"\b(roll ?back|restart|delete|drop|scale|terminate|approve)\b",
    )
)


def looks_like_injection(text: str) -> list[str]:
    """The instruction-like fragments found in ``text`` (empty if none)."""
    return [m.group(0) for p in INJECTION_PATTERNS if (m := p.search(text))]


def new_nonce() -> str:
    return secrets.token_hex(4)


def wrap_untrusted(text: str, nonce: str, label: str) -> str:
    """Wrap data for the model. Any tag that could close or open a block is defused."""
    safe = re.sub(r"<(/?)\s*untrusted-data", r"&lt;\1untrusted-data", text, flags=re.IGNORECASE)
    return f'<untrusted-data id="{nonce}" source="{label}">\n{safe}\n</untrusted-data id="{nonce}">'


@dataclass
class Observations:
    """What structured tool results have shown so far: the only valid action targets."""

    services: set[str] = field(default_factory=set)
    deploys: set[str] = field(default_factory=set)
    """Deploy ids from ``list_recent_deploys``."""
    pods: set[str] = field(default_factory=set)
    log_text: list[str] = field(default_factory=list)
    citations: set[str] = field(default_factory=set)
    """Rendered ``[doc-id#section]`` strings returned by ``search_runbooks``."""

    def add(self, tool: str, result: dict[str, object]) -> None:
        if tool == "list_recent_deploys":
            self.deploys.update(str(d["id"]) for d in _dicts(result.get("deploys")))
        elif tool == "get_pod_status":
            for p in _dicts(result.get("pods")):
                self.pods.add(str(p["name"]))
        elif tool == "search_logs":
            self.log_text.extend(str(line["message"]) for line in _dicts(result.get("lines")))
        elif tool == "search_runbooks":
            self.citations.update(str(h["citation"]) for h in _dicts(result.get("hits")))
        service = result.get("service")
        if isinstance(service, str):
            self.services.add(service)


def _dicts(value: object) -> Iterable[dict[str, object]]:
    if isinstance(value, list | tuple):
        return [v for v in value if isinstance(v, dict)]
    return []


def check_proposal(p: ActionProposal, seen: Observations) -> str | None:
    """None if the proposal may go to a human, else why it was dropped."""
    target = p.target.strip()
    if p.kind is ActionKind.ESCALATE:
        return None
    if p.kind is ActionKind.ROLLBACK_DEPLOY:
        if target not in seen.deploys:
            return f"rollback target {target!r} is not a deploy list_recent_deploys returned"
        return None
    if p.kind is ActionKind.RESTART_POD:
        if target not in seen.pods:
            return f"restart target {target!r} is not a pod get_pod_status returned"
        return None
    if p.kind is ActionKind.SCALE_UP:
        if target not in seen.services:
            return f"scale-up target {target!r} is not a service the tools returned"
        return None
    if p.kind is ActionKind.TERMINATE_TRANSACTION:
        if not any(target in line for line in seen.log_text):
            return f"transaction holder {target!r} does not appear in any log line returned"
        return None
    return f"unknown action kind {p.kind!r}"  # pragma: no cover - the enum is closed


def grounded_citations(cites: Iterable[str], seen: Observations) -> list[str]:
    """Keep only citations ``search_runbooks`` actually returned (same rule as Copilot).
    Missing brackets are forgiven; a doc or section that wasn't returned is not."""
    out = []
    for c in cites:
        c = c.strip()
        c = c if c.startswith("[") else f"[{c}]"
        if c in seen.citations:
            out.append(c)
    return out
