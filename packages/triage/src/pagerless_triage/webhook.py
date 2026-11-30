"""``POST /alerts``: where Alertmanager (or ``pagerless-demo replay``) sends alerts.

Each firing alert becomes an ``Incident``. Until Sift exists, the conversion reads the
alert's labels and annotations directly (``incident_from_alert``); Sift replaces that step,
and the Triage agent will run on each incident once it exists. Incidents are kept in
memory and listed at ``GET /incidents``. With ``record_dir`` set, every payload is also
saved as JSON, so a live alert can be replayed later or turned into a Bench scenario.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import Incident, Severity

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


class IncidentRecord(BaseModel):
    id: str
    alertname: str
    status: Literal["firing", "resolved"]
    incident: Incident | None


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


def create_app(max_records: int = 200, record_dir: Path | None = None) -> FastAPI:
    app = FastAPI(title="Pagerless alerts webhook")
    records: deque[IncidentRecord] = deque(maxlen=max_records)

    @app.post("/alerts", status_code=202)
    async def alerts(payload: AlertmanagerPayload, request: Request) -> dict[str, list[str]]:
        if record_dir is not None:
            name = payload.alerts[0].labels.get("alertname", "alert")
            out = record_dir / f"{time.strftime('%Y%m%dT%H%M%S')}-{name}-{payload.status}.json"
            out.write_bytes(await request.body())
        ids = []
        for alert in payload.alerts:
            rec_id = f"{alert.fingerprint or 'nofp'}-{alert.startsAt or 'now'}"
            incident = incident_from_alert(alert) if alert.status == "firing" else None
            records.append(
                IncidentRecord(
                    id=rec_id,
                    alertname=alert.labels.get("alertname", ""),
                    status=alert.status,
                    incident=incident,
                )
            )
            log.info("alert %s %s -> %s", alert.labels.get("alertname"), alert.status, rec_id)
            ids.append(rec_id)
        return {"received": ids}

    @app.get("/incidents")
    async def incidents() -> list[IncidentRecord]:
        return list(records)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
