from pathlib import Path

from pagerless_bench.gate import GateConfig, MetricRule, evaluate_gate

CONFIG = GateConfig(
    rules={
        "recall@5": MetricRule(floor=0.7, max_drop=0.02),
        "p95_ms": MetricRule(max_drop=50, lower_is_better=True),
    }
)


def test_pass() -> None:
    r = evaluate_gate({"recall@5": 0.80, "p95_ms": 120}, {"recall@5": 0.81, "p95_ms": 100}, CONFIG)
    assert r.passed, r.to_markdown()


def test_regression_fails() -> None:
    r = evaluate_gate({"recall@5": 0.75, "p95_ms": 100}, {"recall@5": 0.80, "p95_ms": 100}, CONFIG)
    assert not r.passed
    assert "worse than baseline by 0.050" in r.to_markdown()


def test_floor_fails_even_without_regression() -> None:
    r = evaluate_gate({"recall@5": 0.6, "p95_ms": 1}, {"recall@5": 0.6, "p95_ms": 1}, CONFIG)
    assert not r.passed and "below floor" in r.to_markdown()


def test_latency_lower_is_better() -> None:
    r = evaluate_gate({"recall@5": 0.9, "p95_ms": 200}, {"recall@5": 0.9, "p95_ms": 100}, CONFIG)
    assert [c.metric for c in r.checks if not c.passed] == ["p95_ms"]


def test_missing_metric_fails_by_default() -> None:
    r = evaluate_gate({"recall@5": 0.9}, {"recall@5": 0.9}, CONFIG)
    assert not r.passed


def test_repo_gate_config_parses() -> None:
    cfg = GateConfig.from_yaml(Path(__file__).parent.parent / "configs" / "copilot-retrieval.yaml")
    assert "recall@5" in cfg.rules
