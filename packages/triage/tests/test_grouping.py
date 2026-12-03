from pagerless_core import Incident, Severity
from pagerless_triage.grouping import (
    MAX_ATTACHED,
    AlertGrouper,
    by_service,
    group_incident,
)


def inc(raw: str, component: str | None = "db-pool", sev: Severity = Severity.HIGH) -> Incident:
    return Incident(
        service="checkout", severity=sev, symptom="s", suspected_component=component, raw=raw
    )


def test_same_key_within_window_joins_one_group() -> None:
    g = AlertGrouper(window_s=300)
    assert g.add("a", inc("one"), 0)[0] == "new"
    decision, group = g.add("b", inc("two"), 200)
    assert decision == "joined" and group is not None and group.alert_ids == ["a", "b"]


def test_window_slides_on_last_alert_and_expires() -> None:
    g = AlertGrouper(window_s=300)
    g.add("a", inc("1"), 0)
    assert g.add("b", inc("2"), 250)[0] == "joined"
    assert g.add("c", inc("3"), 500)[0] == "joined"  # 250 s after b
    assert g.add("d", inc("4"), 900)[0] == "new"  # 400 s after c


def test_different_component_opens_its_own_group() -> None:
    g = AlertGrouper()
    g.add("a", inc("1", "db-pool"), 0)
    assert g.add("b", inc("2", "dns"), 10)[0] == "new"


def test_service_key_merges_components() -> None:
    g = AlertGrouper(key=by_service)
    g.add("a", inc("1", "db-pool"), 0)
    assert g.add("b", inc("2", "dns"), 10)[0] == "joined"


def test_duplicate_and_noise_make_no_group() -> None:
    g = AlertGrouper()
    g.add("a", inc("same"), 0)
    assert g.add("b", inc("same"), 30)[0] == "duplicate"
    assert g.add("c", inc("hello", sev=Severity.INFO), 40) == ("noise", None)


def test_vague_alert_attaches_only_when_asked() -> None:
    plain, vague = AlertGrouper(), AlertGrouper(attach_vague=True)
    for g in (plain, vague):
        g.add("a", inc("1", "dns"), 0)
    assert plain.add("b", inc("2", "api"), 5)[0] == "new"
    assert vague.add("b", inc("2", "api"), 5)[0] == "joined"


def test_specific_alert_adopts_vague_only_group() -> None:
    g = AlertGrouper(attach_vague=True)
    g.add("a", inc("1", "api"), 0)
    decision, group = g.add("b", inc("2", "dns"), 5)
    assert decision == "joined" and group is not None and group.key == "checkout/dns"
    assert g.add("c", inc("3", "db-pool"), 6)[0] == "new"  # the group is specific now


def test_group_incident_uses_specific_lead_worst_severity_and_caps_alerts() -> None:
    g = AlertGrouper(attach_vague=True)
    g.add("a", inc("first", "api", Severity.MEDIUM), 0)
    _, group = g.add("b", inc("second", "dns", Severity.CRITICAL), 1)
    for n in range(MAX_ATTACHED + 2):
        g.add(f"x{n}", inc(f"more {n}", "dns"), 2 + n)
    assert group is not None
    out = group_incident(group)
    assert out.suspected_component == "dns" and out.severity == Severity.CRITICAL
    assert "[alert 1 of 9]\nfirst" in out.raw and "4 more alerts" in out.raw
    assert "more 6" not in out.raw


def test_group_of_one_is_unchanged() -> None:
    g = AlertGrouper()
    _, group = g.add("a", inc("only"), 0)
    assert group is not None and group_incident(group).raw == "only"
