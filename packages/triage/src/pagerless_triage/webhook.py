"""``POST /alerts``: where Alertmanager (or ``pagerless-demo replay``) sends alerts.

Each firing alert becomes an ``Incident``. Until Sift exists, the conversion reads the
alert's labels and annotations directly (``incident_from_alert``); Sift replaces that step.
With an agent configured, each firing alert starts an investigation in the background; it
pauses at the approval prompt, and ``POST /incidents/{id}/decisions`` answers it. Incidents
are kept in memory and listed at ``GET /incidents``. With ``record_dir`` set, every payload is also
saved as JSON, so a live alert can be replayed later or turned into a Bench scenario.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import Incident, Severity
from pagerless_core.tracing import SpanKind, span
from pagerless_triage.agent_types import ActionProposal, TriageResult

if TYPE_CHECKING:
    from pagerless_triage.agent import Investigation, LangGraphTriageAgent

log = logging.getLogger("pagerless_triage.webhook")

_SEVERITY = {
    "critical": Severity.CRITICAL,
    "page": Severity.CRITICAL,
    "high": Severity.HIGH,
    "error": Severity.HIGH,
    "warning": Severity.MEDIUM,
    "medium": Severity.MEDIUM,
    "low": Severity.LOW,
    "info": Severity.INFO,
}


class Alert(BaseModel):
    """One alert in an Alertmanager webhook payload (fields we don't use are ignored)."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str = ""  # Alertmanager's field name
    fingerprint: str = ""


class AlertmanagerPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["firing", "resolved"]
    receiver: str = ""
    alerts: list[Alert] = Field(min_length=1, max_length=100)


TriageStatus = Literal["off", "investigating", "awaiting_approval", "done", "failed"]


class IncidentRecord(BaseModel):
    id: str
    alertname: str
    status: Literal["firing", "resolved"]
    incident: Incident | None
    triage: TriageStatus = "off"
    proposals: list[ActionProposal] = Field(default_factory=list)
    """Waiting for a human when ``triage`` is ``awaiting_approval``."""
    result: TriageResult | None = None
    error: str | None = None


class Decisions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: list[bool]
    """One answer per pending proposal, in order."""


def incident_from_alert(alert: Alert) -> Incident:
    """Map an alert's labels to an ``Incident``. A stand-in for Sift, not a parser."""
    labels, ann = alert.labels, alert.annotations
    return Incident(
        service=labels.get("service") or labels.get("job") or "unknown",
        severity=_SEVERITY.get(labels.get("severity", "").lower(), Severity.MEDIUM),
        symptom=ann.get("summary") or labels.get("alertname", "alert fired"),
        error_signature=None,
        suspected_component=labels.get("component"),
        raw=json.dumps(alert.model_dump(), sort_keys=True),
    )


def create_app(
    max_records: int = 200,
    record_dir: Path | None = None,
    agent: LangGraphTriageAgent | None = None,
) -> FastAPI:
    app = FastAPI(title="Pagerless alerts webhook")
    records: deque[IncidentRecord] = deque(maxlen=max_records)
    investigations: dict[str, Investigation] = {}
    tasks: set[asyncio.Task[None]] = set()

    def find(rec_id: str) -> IncidentRecord:
        for rec in records:
            if rec.id == rec_id:
                return rec
        raise HTTPException(404, f"no incident {rec_id!r}")

    async def investigate(rec: IncidentRecord, incident: Incident) -> None:
        assert agent is not None
        from pagerless_triage.agent import Pending

        inv = agent.investigation(incident)
        investigations[rec.id] = inv
        try:
            out = await inv.start()
        except Exception as e:  # keep the webhook up; the record shows what went wrong
            log.exception("investigation %s failed", rec.id)
            rec.triage, rec.error = "failed", f"{type(e).__name__}: {e}"[:500]
            return
        if isinstance(out, Pending):
            rec.triage, rec.proposals = "awaiting_approval", list(out.proposals)
        else:
            rec.triage, rec.result = "done", out

    @app.post("/alerts", status_code=202)
    async def alerts(payload: AlertmanagerPayload, request: Request) -> dict[str, list[str]]:
        if record_dir is not None:
            name = payload.alerts[0].labels.get("alertname", "alert")
            out = record_dir / f"{time.strftime('%Y%m%dT%H%M%S')}-{name}-{payload.status}.json"
            out.write_bytes(await request.body())
        ids = []
        for alert in payload.alerts:
            rec_id = f"{alert.fingerprint or 'nofp'}-{alert.startsAt or 'now'}"
            if agent and alert.status == "firing" and any(r.id == rec_id for r in records):
                ids.append(rec_id)  # Alertmanager re-sends firing alerts; investigate once
                continue
            incident = incident_from_alert(alert) if alert.status == "firing" else None
            rec = IncidentRecord(
                id=rec_id,
                alertname=alert.labels.get("alertname", ""),
                status=alert.status,
                incident=incident,
            )
            records.append(rec)
            log.info("alert %s %s -> %s", alert.labels.get("alertname"), alert.status, rec_id)
            ids.append(rec_id)
            if agent is None or incident is None:
                continue
            attrs = {
                "pagerless.alert.name": rec.alertname,
                "pagerless.alert.fingerprint": alert.fingerprint,
                "pagerless.incident.id": rec_id,
            }
            with span("alert.webhook", SpanKind.CHAIN, attrs):
                rec.triage = "investigating"
                # The task copies the current context, so the investigation joins this trace.
                task = asyncio.create_task(investigate(rec, incident))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        return {"received": ids}

    @app.post("/incidents/{rec_id}/decisions")
    async def decide(rec_id: str, decisions: Decisions) -> IncidentRecord:
        """A human's answers to the pending proposals. Approved actions are only simulated."""
        rec = find(rec_id)
        if rec.triage != "awaiting_approval":
            raise HTTPException(409, f"incident {rec_id!r} is not awaiting approval")
        if len(decisions.approve) != len(rec.proposals):
            raise HTTPException(422, f"expected {len(rec.proposals)} answers")
        rec.result = await investigations.pop(rec_id).resume(decisions.approve)
        rec.triage, rec.proposals = "done", []
        return rec

    @app.get("/incidents/{rec_id}")
    async def incident(rec_id: str) -> IncidentRecord:
        return find(rec_id)

    @app.get("/incidents")
    async def incidents() -> list[IncidentRecord]:
        return list(records)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
