"""CI regression gate.

Compares a run's flat metrics against a committed baseline using two kinds of rule:

* floor: metric must be >= an absolute value (catches "it was always bad")
* max_drop: metric may not fall more than X below baseline (catches regressions)

Judge-based metrics are noisy, so they get looser ``max_drop`` values than the
deterministic retrieval metrics. See configs/gate.yaml.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class MetricRule(BaseModel):
    floor: float | None = None
    max_drop: float | None = Field(default=None, ge=0)
    # Lower-is-better metrics (latency, cost) flip the comparison.
    lower_is_better: bool = False


class GateConfig(BaseModel):
    rules: dict[str, MetricRule]
    # A metric named in rules but missing from the run fails the gate unless this is set.
    allow_missing: bool = False

    @classmethod
    def from_yaml(cls, path: Path) -> GateConfig:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@dataclass(frozen=True)
class Check:
    metric: str
    passed: bool
    current: float | None
    baseline: float | None
    reason: str


@dataclass(frozen=True)
class GateResult:
    checks: list[Check]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    def to_markdown(self) -> str:
        """Table suitable for a PR comment or $GITHUB_STEP_SUMMARY."""
        lines = [
            f"### Bench gate: {'PASS' if self.passed else 'FAIL'}",
            "",
            "| metric | baseline | current | delta | status |",
            "|---|---:|---:|---:|---|",
        ]
        for c in self.checks:
            base = "n/a" if c.baseline is None else f"{c.baseline:.3f}"
            cur = "n/a" if c.current is None else f"{c.current:.3f}"
            delta = (
                f"{c.current - c.baseline:+.3f}"
                if c.current is not None and c.baseline is not None
                else ""
            )
            status = "ok" if c.passed else f"**FAIL**: {c.reason}"
            lines.append(f"| {c.metric} | {base} | {cur} | {delta} | {status} |")
        return "\n".join(lines)


def evaluate_gate(
    current: Mapping[str, float], baseline: Mapping[str, float], config: GateConfig
) -> GateResult:
    checks: list[Check] = []
    for name, rule in sorted(config.rules.items()):
        cur = current.get(name)
        base = baseline.get(name)
        if cur is None:
            checks.append(Check(name, config.allow_missing, None, base, "missing from run"))
            continue
        sign = -1.0 if rule.lower_is_better else 1.0
        failures: list[str] = []
        if rule.floor is not None and sign * cur < sign * rule.floor:
            cmp = "above" if rule.lower_is_better else "below"
            failures.append(f"{cmp} floor {rule.floor:g}")
        if rule.max_drop is not None and base is not None:
            worsened_by = sign * (base - cur)
            if worsened_by > rule.max_drop + 1e-12:
                failures.append(f"worse than baseline by {worsened_by:.3f} > {rule.max_drop:g}")
        checks.append(Check(name, not failures, cur, base, "; ".join(failures)))
    return GateResult(checks)
