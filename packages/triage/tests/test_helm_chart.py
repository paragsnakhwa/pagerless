"""The Helm chart keeps Triage read-only and stays in step with the Compose demo.

Renders the chart with `helm template` when helm is installed (skipped otherwise, e.g. in
CI without it); the alert-rules check needs nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
CHART = REPO / "deploy" / "helm" / "pagerless"


def test_chart_alert_rules_match_the_compose_demo() -> None:
    assert (CHART / "files" / "alerts.yml").read_text() == (
        REPO / "deploy" / "demo" / "alerts.yml"
    ).read_text()


def _render(*sets: str) -> list[dict[str, Any]]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm not installed")
    args = [helm, "template", "pagerless", str(CHART), "-n", "pagerless"]
    for s in sets:
        args += ["--set", s]
    out = subprocess.run(args, check=True, capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def test_triage_role_is_read_only_and_namespaced() -> None:
    docs = _render()
    roles = [d for d in docs if d["kind"] in ("Role", "ClusterRole")]
    assert [(r["kind"], r["metadata"]["name"]) for r in roles] == [("Role", "triage-read-only")]
    role = roles[0]
    assert role["metadata"]["namespace"] == "pagerless-sandbox"
    for rule in role["rules"]:
        assert set(rule["verbs"]) <= {"get", "list"}
        assert set(rule["resources"]) <= {"pods", "pods/log", "events"}
    assert not [d for d in docs if d["kind"] == "ClusterRoleBinding"]


def test_only_triage_gets_a_service_account_token() -> None:
    for d in _render():
        if d["kind"] != "Deployment":
            continue
        spec = d["spec"]["template"]["spec"]
        if d["metadata"]["name"] == "triage":
            assert spec["serviceAccountName"] == "triage"
        else:
            assert spec.get("automountServiceAccountToken") is False, d["metadata"]["name"]


def test_every_container_has_probes_and_limits() -> None:
    for d in _render("phoenix.enabled=true"):
        if d["kind"] != "Deployment":
            continue
        for c in d["spec"]["template"]["spec"]["containers"]:
            assert "readinessProbe" in c and "livenessProbe" in c, c["name"]
            assert c["resources"]["limits"]["memory"], c["name"]


def test_hpa_and_fixed_replicas_are_exclusive() -> None:
    on = {d["kind"]: d for d in _render() if d["metadata"]["name"] == "gateway"}
    assert "HorizontalPodAutoscaler" in on and "replicas" not in on["Deployment"]["spec"]
    off = {
        d["kind"]: d
        for d in _render("gateway.autoscaling.enabled=false", "gateway.replicas=3")
        if d["metadata"]["name"] == "gateway"
    }
    assert "HorizontalPodAutoscaler" not in off and off["Deployment"]["spec"]["replicas"] == 3
