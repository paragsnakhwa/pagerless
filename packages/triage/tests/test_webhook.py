import json
from pathlib import Path

from fastapi.testclient import TestClient

from pagerless_core import Severity
from pagerless_triage.webhook import Alert, create_app, incident_from_alert

ALERTS = Path(__file__).resolve().parents[3] / "deploy" / "demo" / "alerts"


def test_incident_from_alert_maps_labels() -> None:
    alert = Alert(
        status="firing",
        labels={"alertname": "X", "service": "checkout", "severity": "warning", "component": "db"},
        annotations={"summary": "pool saturated"},
    )
    inc = incident_from_alert(alert)
    assert (inc.service, inc.severity, inc.symptom) == (
        "checkout",
        Severity.MEDIUM,
        "pool saturated",
    )
    assert inc.suspected_component == "db"
    assert json.loads(inc.raw)["labels"]["alertname"] == "X"


def test_recorded_alerts_become_incidents() -> None:
    client = TestClient(create_app())
    files = sorted(ALERTS.glob("*.json"))
    assert len(files) >= 3
    for f in files:
        r = client.post("/alerts", json=json.loads(f.read_text()))
        assert r.status_code == 202, r.text
    records = client.get("/incidents").json()
    assert {r["incident"]["service"] for r in records if r["incident"]} == {"checkout"}


def test_rejects_non_alertmanager_payload() -> None:
    assert TestClient(create_app()).post("/alerts", json={"hello": 1}).status_code == 422
