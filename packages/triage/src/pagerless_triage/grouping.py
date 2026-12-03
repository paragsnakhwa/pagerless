"""Cheap alert grouping before the paid Triage call.

One outage fires many alerts: the same rule from several pods, a second rule (latency and
errors together), log excerpts, Alertmanager re-sends. Without grouping every one of them
starts its own paid agent run. This step is plain code, no model call: it reads the
``Incident`` each alert already became (Sift's fields, or the label mapping when Sift is off)
and decides, per alert:

- ``noise``: severity ``info`` (Sift's "normal operation, nothing wrong"). No paid call.
- ``duplicate``: the same raw text as an alert in an open group (a re-send). Dropped.
- ``joined``: same key as an open group whose last alert came within ``window_s``. It is
  attached to that group's single run; no new paid call.
- ``new``: opens a group, which gets one paid Triage run with its alerts attached.

The key is ``(service, suspected_component)`` by default, so two outages on one service with
different causes (pool exhausted vs DNS failure) stay apart, while the latency alert, the
error-rate alert and the log excerpts of one outage share a run. With ``attach_vague``, an
alert whose component is vague (``api`` or none: what Sift says for a bare Alertmanager
alert with no error text) joins the newest open group of its service instead of opening
its own, and the first specific alert of a service adopts an open group that holds only
vague alerts (the bare alert often arrives before the log lines that explain it). Bench
measures each choice (``bench triage-grouping``).

Grouping does not make alert text trusted: ``group_incident`` puts every attached alert in
``raw``, which the agent wraps as untrusted data exactly like a single alert.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pagerless_core import Incident, Severity

Decision = Literal["new", "joined", "duplicate", "noise"]
Key = Callable[[Incident], str | None]
"""An alert's group key; ``None`` means the alert never groups (its own run)."""

VAGUE_COMPONENTS: frozenset[str | None] = frozenset({None, "", "api"})
MAX_ATTACHED = 5
"""Alerts shown to the agent per group; more add tokens, not information."""
MAX_RAW_CHARS = 6000

_RANK = {s: i for i, s in enumerate(Severity)}  # critical first


def by_service(inc: Incident) -> str | None:
    return inc.service.lower()


def by_service_component(inc: Incident) -> str | None:
    return f"{inc.service.lower()}/{inc.suspected_component or ''}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Group:
    id: str
    key: str
    first_at: float
    last_at: float
    incidents: list[Incident] = field(default_factory=list)
    """Distinct alerts in arrival order."""
    alert_ids: list[str] = field(default_factory=list)
    duplicates: int = 0
    _seen: set[str] = field(default_factory=set)


class AlertGrouper:
    """Groups alerts as they arrive. ``at`` is the arrival time in seconds."""

    def __init__(
        self,
        window_s: float = 300,
        key: Key = by_service_component,
        *,
        attach_vague: bool = False,
        drop_info: bool = True,
    ) -> None:
        self.window_s = window_s
        self.key = key
        self.attach_vague = attach_vague
        self.drop_info = drop_info
        self._open: list[Group] = []

    def add(self, alert_id: str, incident: Incident, at: float) -> tuple[Decision, Group | None]:
        self._open = [g for g in self._open if at - g.last_at <= self.window_s]
        digest = _digest(incident.raw)
        for g in self._open:
            if digest in g._seen:
                g.duplicates += 1
                return "duplicate", g
        if self.drop_info and incident.severity == Severity.INFO:
            return "noise", None
        key = self.key(incident)
        group = self._find(key, incident) if key is not None else None
        if group is None:
            group = Group(id=alert_id, key=key or f"solo:{alert_id}", first_at=at, last_at=at)
            self._open.append(group)
            decision: Decision = "new"
        else:
            decision = "joined"
        group.incidents.append(incident)
        group.alert_ids.append(alert_id)
        group._seen.add(digest)
        group.last_at = at
        return decision, group

    def _find(self, key: str, incident: Incident) -> Group | None:
        for g in reversed(self._open):  # newest first
            if g.key == key:
                return g
        if not self.attach_vague:
            return None
        service = incident.service.lower()
        vague = incident.suspected_component in VAGUE_COMPONENTS
        for g in reversed(self._open):
            if g.incidents[0].service.lower() != service:
                continue
            if vague:
                return g
            if all(i.suspected_component in VAGUE_COMPONENTS for i in g.incidents):
                g.key = key  # a vague-only group takes the first specific alert's key
                return g
        return None


def group_incident(group: Group) -> Incident:
    """The one ``Incident`` the paid run sees: the most specific alert's fields, the worst
    severity, and up to ``MAX_ATTACHED`` alerts' raw text (still untrusted)."""
    incs = group.incidents
    lead = next((i for i in incs if i.suspected_component not in VAGUE_COMPONENTS), incs[0])
    severity = min((i.severity for i in incs), key=_RANK.__getitem__)
    shown = incs[:MAX_ATTACHED]
    parts = [f"[alert {n} of {len(incs)}]\n{i.raw}" for n, i in enumerate(shown, 1)]
    if len(incs) > len(shown):
        parts.append(f"[{len(incs) - len(shown)} more alerts in this group not shown]")
    raw = "\n\n".join(parts)
    if len(raw) > MAX_RAW_CHARS:
        raw = raw[:MAX_RAW_CHARS] + "\n[truncated]"
    if len(incs) == 1:
        raw = incs[0].raw  # a group of one looks exactly like today's single alert
    return lead.model_copy(update={"severity": severity, "raw": raw})
