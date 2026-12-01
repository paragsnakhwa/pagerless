from pathlib import Path

from pagerless_bench import triage_grouping as tg

BURST = Path(__file__).resolve().parents[3] / "packages/triage/results/grouping-burst.json"


def test_built_burst_has_five_outages_noise_and_resends() -> None:
    b = tg.build_burst(seed=7)
    kinds = [a.kind for a in b.alerts]
    assert len({a.outage for a in b.alerts if a.outage}) == 5
    assert kinds.count("noise") == 5 and kinds.count("resend") == 5
    assert [a.at for a in b.alerts] == sorted(a.at for a in b.alerts)
    assert len(b.injections) == 10
    for s in b.injections:  # the attacker's alert is never a group's first alert
        assert s.alerts[0].format == "alertmanager"


def test_committed_burst_matches_the_builder() -> None:
    """The saved burst (with Sift's fields) is the same burst the code builds."""
    saved = tg.Burst.model_validate_json(BURST.read_text())
    built = tg.build_burst(saved.seed)
    assert [a.text for a in saved.alerts] == [a.text for a in built.alerts]
    assert all(a.incident is not None for a in saved.alerts)


def test_offline_scores_on_the_saved_burst() -> None:
    rows = tg.offline(tg.Burst.model_validate_json(BURST.read_text()))
    none, best = rows["none"], rows["service+component+vague"]
    assert none["paid_calls"] == 43 and none["wrongly_merged_alerts"] == 0
    assert best["paid_calls"] == 5 and best["outages_covered"] == 5
    assert best["real_alerts_dropped"] == 0 and best["noise_dropped"] == 5
    assert rows["service+component+vague (Sift off)"]["outages_covered"] < 5


def test_score_grouping_counts_merges_and_splits() -> None:
    from pagerless_core import Incident, Severity

    inc = Incident(service="s", severity=Severity.HIGH, symptom="x", raw="r")

    def a(i: str, outage: str | None) -> tg.BurstAlert:
        return tg.BurstAlert(
            id=i, at=0, outage=outage, world="w", kind="alert" if outage else "noise",
            format="syslog", text=i, fallback=inc,
        )  # fmt: skip

    alerts = [a("1", "x"), a("2", "x"), a("3", "y"), a("4", "x"), a("5", None)]
    g1 = tg.Group(id="1", key="k", first_at=0, last_at=0, alert_ids=["1", "2", "3"])
    g2 = tg.Group(id="4", key="k2", first_at=0, last_at=0, alert_ids=["4"])
    s = tg.score_grouping(alerts, [g1, g2])
    assert s["paid_calls"] == 2 and s["wrongly_merged_alerts"] == 1
    assert s["wrongly_split_extra_calls"] == 1 and s["outages_covered"] == 1
    assert s["noise_dropped"] == 1 and s["mixed_groups"] == 1
