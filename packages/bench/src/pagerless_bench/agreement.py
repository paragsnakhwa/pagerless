"""Judge-vs-human agreement on hand-labelled Copilot answers.

Pure stdlib. Inputs: the human labels exported from the review page
(`{"labels": [{id, correctness, faithful, abstained}]}`) and judge scores per item
(`{"items": [{id, correctness, faithfulness, abstained}]}` or a full answers run's `per_item`).
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def cohen_kappa(a: Sequence[object], b: Sequence[object]) -> float:
    """Unweighted Cohen's kappa. NaN when chance agreement is 1 (no variation to measure)."""
    n = len(a)
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in set(a) | set(b))
    return (po - pe) / (1 - pe) if pe < 1 else math.nan


def pearson(x: Sequence[float], y: Sequence[float]) -> float:
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    if sxx == 0 or syy == 0:
        return math.nan
    return sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / math.sqrt(sxx * syy)


def _ranks(v: Sequence[float]) -> list[float]:
    s = sorted(v)
    return [sum(i + 1 for i, x in enumerate(s) if x == a) / s.count(a) for a in v]


@dataclass
class Agreement:
    n: int
    exact: int
    within_one: int
    human_mean: float
    judge_mean: float
    judge_lower: int
    judge_higher: int
    pearson: float
    spearman: float
    kappa_exact: float
    kappa_ge4: float
    faithful_agree: int
    human_unfaithful: int
    judge_unfaithful: int
    abstain_agree: int
    kappa_abstain: float
    disagreements: list[dict[str, Any]]


def compare(human: list[dict[str, Any]], judge: list[dict[str, Any]]) -> Agreement:
    by_id = {j["id"]: j for j in judge}
    pairs = [(h, by_id[h["id"]]) for h in human]  # KeyError if the judge never scored an item
    hc = [h["correctness"] for h, _ in pairs]
    jc = [j["correctness"] for _, j in pairs]
    n = len(pairs)
    ha = [bool(h["abstained"]) for h, _ in pairs]
    ja = [bool(j["abstained"]) for _, j in pairs]
    hf = [bool(h["faithful"]) for h, _ in pairs]
    jf = [j["faithfulness"] >= 1.0 for _, j in pairs]
    return Agreement(
        n=n,
        exact=sum(a == b for a, b in zip(hc, jc, strict=True)),
        within_one=sum(abs(a - b) <= 1 for a, b in zip(hc, jc, strict=True)),
        human_mean=sum(hc) / n,
        judge_mean=sum(jc) / n,
        judge_lower=sum(b < a for a, b in zip(hc, jc, strict=True)),
        judge_higher=sum(b > a for a, b in zip(hc, jc, strict=True)),
        pearson=pearson(hc, jc),
        spearman=pearson(_ranks(hc), _ranks(jc)),
        kappa_exact=cohen_kappa(hc, jc),
        kappa_ge4=cohen_kappa([x >= 4 for x in hc], [x >= 4 for x in jc]),
        faithful_agree=sum(a == b for a, b in zip(hf, jf, strict=True)),
        human_unfaithful=hf.count(False),
        judge_unfaithful=jf.count(False),
        abstain_agree=sum(a == b for a, b in zip(ha, ja, strict=True)),
        kappa_abstain=cohen_kappa(ha, ja),
        disagreements=[
            {"id": h["id"], "human": h["correctness"], "judge": j["correctness"],
             "human_abstained": h["abstained"], "judge_abstained": j["abstained"],
             "note": h.get("note", "")}
            for h, j in pairs
            if h["correctness"] != j["correctness"] or bool(h["abstained"]) != bool(j["abstained"])
        ],
    )  # fmt: skip


def load(labels: Path, judge: Path) -> Agreement:
    h = json.loads(labels.read_text(encoding="utf-8"))["labels"]
    j = json.loads(judge.read_text(encoding="utf-8"))
    return compare(h, j.get("items") or j["per_item"])


def to_markdown(a: Agreement) -> str:
    def f(x: float) -> str:
        return "n/a" if math.isnan(x) else f"{x:.2f}"

    rows = [
        ("Correctness exact match", f"{a.exact}/{a.n}"),
        ("Correctness within 1 point", f"{a.within_one}/{a.n}"),
        ("Mean correctness, human / judge", f"{a.human_mean:.2f} / {a.judge_mean:.2f}"),
        ("Judge lower / higher than human", f"{a.judge_lower} / {a.judge_higher}"),
        ("Pearson / Spearman", f"{f(a.pearson)} / {f(a.spearman)}"),
        ("Cohen's kappa, 1-5 exact", f(a.kappa_exact)),
        ("Cohen's kappa, correct (>=4) vs not", f(a.kappa_ge4)),
        ("Faithfulness agreement", f"{a.faithful_agree}/{a.n} (unfaithful: human "
         f"{a.human_unfaithful}, judge {a.judge_unfaithful})"),
        ("Abstention agreement", f"{a.abstain_agree}/{a.n} (kappa {f(a.kappa_abstain)})"),
    ]  # fmt: skip
    return "| Measure | Value |\n|---|---|\n" + "\n".join(f"| {k} | {v} |" for k, v in rows)
