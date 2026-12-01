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


def test_agent_investigates_alert_and_waits_for_approval() -> None:
    import time

    from mcp import Client

    from pagerless_triage.agent import LangGraphTriageAgent
    from pagerless_triage.backends.simulator import SimulatorBackend, load_scenario
    from pagerless_triage.runbooks import RunbookSearch
    from pagerless_triage.server import build_server
    from pagerless_triage.testing import ScriptedModel, finish, tool

    backend = SimulatorBackend(load_scenario("checkout-pool-exhaustion"))
    server = build_server(backend, RunbookSearch(lambda q, k: [], "fake"))
    model = ScriptedModel(
        [
            tool("get_pod_status", service="checkout"),
            finish([{"kind": "restart_pod", "target": "checkout-7d9f8b6c5-x2x4p", "reason": "r"}]),
        ]
    )
    agent = LangGraphTriageAgent(model, lambda: Client(server), backend.services)
    payload = json.loads((ALERTS / "checkout-pool-exhausted.json").read_text())
    with TestClient(create_app(agent=agent)) as client:
        rec_id = client.post("/alerts", json=payload).json()["received"][0]
        client.post("/alerts", json=payload)  # Alertmanager re-sends; no second investigation
        for _ in range(100):
            rec = client.get(f"/incidents/{rec_id}").json()
            if rec["triage"] != "investigating":
                break
            time.sleep(0.05)
        assert rec["triage"] == "awaiting_approval", rec
        assert [p["kind"] for p in rec["proposals"]] == ["restart_pod"]
        assert (
            client.post(f"/incidents/{rec_id}/decisions", json={"approve": []}).status_code == 422
        )
        done = client.post(f"/incidents/{rec_id}/decisions", json={"approve": [True]}).json()
        assert done["triage"] == "done"
        assert done["result"]["decisions"][0]["simulated"].startswith("SIMULATED restart_pod")
        again = client.post(f"/incidents/{rec_id}/decisions", json={"approve": [True]})
        assert again.status_code == 409
    assert len(model.calls) == 2
