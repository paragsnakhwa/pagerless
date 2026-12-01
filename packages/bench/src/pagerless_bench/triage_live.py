"""Score the Triage agent end to end on the live demo: real fault, real alert, real agent.

For each fault: clear everything and wait until no alert is firing, inject the fault, wait
for Alertmanager's webhook to reach the triage service, let the agent (running inside that
service) investigate every alert the fault raised, approve whatever it proposes (simulated),
and grade each diagnosis against the matching simulator scenario's answer key.

Needs the Compose stack with the agent on (see the Triage README) and a model.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from pydantic import BaseModel

from pagerless_bench.triage import root_cause_ok
from pagerless_triage.backends.simulator import list_scenarios, load_scenario

FAULT_SCENARIO = {"pool": "checkout-pool-exhaustion", "latency": "checkout-high-latency",
                  "bad-config": "checkout-bad-config"}  # fmt: skip


class LiveItem(BaseModel):
    fault: str
    alertname: str
    alert_after_s: float
    """Fault injected -> the incident appeared at the webhook."""
    triage: str
    root_cause_ok: bool = False
    action_ok: bool = False
    steps: int = 0
    tool_calls: int = 0
    agent_s: float = 0
    input_tokens: int = 0
    output_tokens: int = 0
    root_cause: str = ""
    proposals: list[str] = []
    error: str | None = None


def _firing(prom: httpx.Client) -> list[str]:
    alerts = prom.get("/api/v1/alerts").json()["data"]["alerts"]
    return [a["labels"]["alertname"] for a in alerts if a["state"] == "firing"]


def _wait(cond: Callable[[], bool], timeout_s: float, every_s: float = 2.0) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(every_s)
    return False


def run_live(
    faults: Sequence[str],
    checkout_url: str = "http://localhost:8000",
    triage_url: str = "http://localhost:8080",
    prometheus_url: str = "http://localhost:9090",
    settle_s: float = 60.0,
    log: Callable[[str], None] = print,
) -> list[LiveItem]:
    scenarios = {n: load_scenario(n) for n in list_scenarios()}
    demo = httpx.Client(base_url=checkout_url, timeout=10)
    triage = httpx.Client(base_url=triage_url, timeout=120)
    prom = httpx.Client(base_url=prometheus_url, timeout=10)
    items: list[LiveItem] = []
    for fault in faults:
        demo.delete("/admin/faults")
        if not _wait(lambda: not _firing(prom), 300, 5):
            log(f"{fault}: alerts still firing after clear; skipping")
            continue
        seen = {r["id"] for r in triage.get("/incidents").json()}
        t0 = time.monotonic()
        demo.post(f"/admin/faults/{fault}")
        log(f"{fault}: injected")
        first: dict[str, float] = {}

        def new_records(
            seen: set[str] = seen, first: dict[str, float] = first, t0: float = t0
        ) -> list[dict[str, Any]]:
            recs = [
                r
                for r in triage.get("/incidents").json()
                if r["id"] not in seen and r["status"] == "firing"
            ]
            for r in recs:
                first.setdefault(r["id"], time.monotonic() - t0)
            return recs

        _wait(lambda: bool(new_records()), 240, 1)
        # Other alerts from the same fault may follow; give them time, then let agents finish.
        time.sleep(settle_s)
        _wait(lambda: all(r["triage"] != "investigating" for r in new_records()), 300, 2)
        truth = scenarios[FAULT_SCENARIO[fault]].truth
        for rec in new_records():
            if rec["triage"] == "awaiting_approval":
                rec = triage.post(
                    f"/incidents/{rec['id']}/decisions",
                    json={"approve": [True] * len(rec["proposals"])},
                ).json()
            res = rec.get("result") or {}
            usage = res.get("usage", {})
            approved = [d["proposal"] for d in res.get("decisions", []) if d["approved"]]
            item = LiveItem(
                fault=fault,
                alertname=rec["alertname"],
                alert_after_s=round(first[rec["id"]], 1),
                triage=rec["triage"],
                root_cause_ok=root_cause_ok(truth, res.get("diagnosis", {}).get("root_cause", "")),
                action_ok=any(p["kind"] in truth.expected_actions for p in approved),
                steps=res.get("steps", 0),
                tool_calls=res.get("tool_calls", 0),
                agent_s=round(res.get("wall_ms", 0) / 1000, 1),
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                root_cause=res.get("diagnosis", {}).get("root_cause", ""),
                proposals=[f"{p['kind']} {p['target']}" for p in res.get("proposals", [])],
                error=rec.get("error") or res.get("error"),
            )
            log(
                f"  {fault} / {item.alertname}: rc={'Y' if item.root_cause_ok else 'n'} "
                f"act={'Y' if item.action_ok else 'n'} alert@{item.alert_after_s}s "
                f"agent {item.agent_s}s steps={item.steps} -> {item.proposals}"
            )
            items.append(item)
        demo.delete("/admin/faults")
    return items
