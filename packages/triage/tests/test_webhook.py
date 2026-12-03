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


def _wait_intake(client: TestClient, rec_id: str) -> dict:  # type: ignore[type-arg]
    import time

    for _ in range(100):
        rec = client.get(f"/incidents/{rec_id}").json()
        if rec["intake"] is not None:
            return rec  # type: ignore[no-any-return]
        time.sleep(0.02)
    raise AssertionError("no intake")


def test_sift_fills_the_incident_and_failure_keeps_the_label_mapping() -> None:
    from pagerless_triage.testing import ScriptedModel

    payload = json.loads((ALERTS / "checkout-pool-exhausted.json").read_text())
    record = {
        "service": "checkout",
        "severity": "critical",
        "symptom": "db pool saturated",
        "error_signature": None,
        "suspected_component": "db-pool",
    }
    with TestClient(create_app(sift=ScriptedModel([record]))) as client:
        rec = _wait_intake(client, client.post("/alerts", json=payload).json()["received"][0])
        assert rec["intake"]["source"] == "sift"
        assert rec["incident"]["suspected_component"] == "db-pool"
        assert json.loads(rec["incident"]["raw"])["labels"]["alertname"]

    with TestClient(create_app(sift=ScriptedModel(["not a record"]))) as client:
        rec = _wait_intake(client, client.post("/alerts", json=payload).json()["received"][0])
        assert (rec["intake"]["source"], rec["intake"]["skipped"]) == ("raw", "invalid")
        assert rec["incident"]["service"] == "checkout"  # the label mapping, as before Sift

    with TestClient(create_app()) as client:
        rec = client.get(f"/incidents/{client.post('/alerts', json=payload).json()['received'][0]}")
        assert rec.json()["intake"]["skipped"] == "off"


def test_root_serves_the_ui_page() -> None:
    r = TestClient(create_app()).get("/")
    assert r.status_code == 200
    assert "Pagerless Triage" in r.text
    assert "innerHTML" not in r.text  # alert and log text is untrusted: textContent only


def test_grouping_gives_one_run_per_group_and_skips_noise() -> None:
    import time

    from pagerless_triage.grouping import AlertGrouper
    from pagerless_triage.testing import ScriptedModel

    def alert(name: str, instance: str, severity: str = "critical") -> dict:  # type: ignore[type-arg]
        labels = {"alertname": name, "service": "checkout", "severity": severity}
        return {
            "status": "firing",
            "alerts": [
                {"status": "firing", "labels": labels | {"instance": instance},
                 "fingerprint": instance + name, "startsAt": "2026-12-07T00:00:00Z"}
            ],
        }  # fmt: skip

    def record(severity: str) -> dict:  # type: ignore[type-arg]
        return {
            "service": "checkout",
            "severity": severity,
            "symptom": "s",
            "error_signature": None,
            "suspected_component": "db-pool",
        }

    sift = ScriptedModel([record("critical"), record("critical"), record("info")])
    app = create_app(sift=sift, grouper=AlertGrouper(), group_wait_s=0)
    with TestClient(app) as client:
        first = client.post("/alerts", json=alert("A", "1")).json()["received"][0]
        time.sleep(0.2)
        second = client.post("/alerts", json=alert("B", "2")).json()["received"][0]
        third = client.post("/alerts", json=alert("C", "3", "info")).json()["received"][0]
        for _ in range(100):
            recs = {r["id"]: r for r in client.get("/incidents").json()}
            if recs[second]["triage"] != "off" and recs[third]["triage"] != "off":
                break
            time.sleep(0.02)
    assert recs[second]["triage"] == "grouped" and recs[second]["group_of"] == first
    assert recs[first]["grouped"] == [second]
    assert recs[third]["triage"] == "noise"
