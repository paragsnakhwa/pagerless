"""Judge-vs-human agreement: the numbers behind "can we trust the judge?".

Humans label ~25 answers with the same rubric the judge uses (see ``review.py``). This
module compares those labels with the judge's verdicts from a run file.

* Cohen's kappa: agreement on a yes/no question, corrected for the agreement two raters
  would reach by chance. 0 = no better than chance, 1 = perfect.
* Spearman: do the human and the judge rank answers' correctness (1-5) in the same order?
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path


def cohens_kappa(a: Sequence[bool], b: Sequence[bool]) -> float | None:
    """Kappa for two yes/no raters; None when it is undefined (both always give one answer)."""
    if len(a) != len(b) or not a:
        raise ValueError("need two equal-length, non-empty label lists")
    n = len(a)
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    expected = pa * pb + (1 - pa) * (1 - pb)
    if expected == 1.0:
        return None
    return (observed - expected) / (1 - expected)


def _ranks(xs: Sequence[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1  # ties share the average rank
        i = j + 1
    return ranks


def spearman(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Rank correlation; None when either side never varies."""
    if len(a) != len(b) or len(a) < 2:
        raise ValueError("need two equal-length lists of at least 2 values")
    ra, rb = _ranks(a), _ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb, strict=True))
    va = sum((x - ma) ** 2 for x in ra)
    vb = sum((y - mb) ** 2 for y in rb)
    if va == 0 or vb == 0:
        return None
    return float(cov / (va * vb) ** 0.5)


def category_kappa(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Unweighted kappa over any categories (here the 1-5 scores); None when undefined."""
    n = len(a)
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    expected = sum((a.count(c) / n) * (b.count(c) / n) for c in set(a) | set(b))
    return None if expected == 1.0 else (observed - expected) / (1 - expected)


def compare(
    labels: Sequence[Mapping[str, object]], rows: Sequence[Mapping[str, object]]
) -> dict[str, float | int | None]:
    """Join human labels to judged rows by item id and compute agreement.

    A human label has ``id``, ``correctness`` (1-5), ``faithful`` (bool), ``abstained`` (bool).
    The judge counts as "faithful" when every claim it extracted was supported (score 1.0).
    """
    by_id = {str(r["id"]): r for r in rows}
    pairs = [(lab, by_id[str(lab["id"])]) for lab in labels if str(lab["id"]) in by_id]
    if not pairs:
        raise ValueError("no label ids match the run's item ids")
    human_f = [bool(lab["faithful"]) for lab, _ in pairs]
    judge_f = [float(r["faithfulness"]) >= 1.0 for _, r in pairs]  # type: ignore[arg-type]
    human_a = [bool(lab["abstained"]) for lab, _ in pairs]
    judge_a = [bool(r["abstained"]) for _, r in pairs]
    human_c = [float(lab["correctness"]) for lab, _ in pairs]  # type: ignore[arg-type]
    judge_c = [float(r["correctness"]) for _, r in pairs]  # type: ignore[arg-type]
    n = len(pairs)
    return {
        "n": n,
        "faithful_kappa": cohens_kappa(human_f, judge_f),
        "faithful_agreement": sum(x == y for x, y in zip(human_f, judge_f, strict=True)) / n,
        "abstained_kappa": cohens_kappa(human_a, judge_a),
        "correctness_spearman": spearman(human_c, judge_c),
        "correctness_exact": sum(x == y for x, y in zip(human_c, judge_c, strict=True)) / n,
        "correctness_within_1": sum(abs(x - y) <= 1 for x, y in zip(human_c, judge_c, strict=True))
        / n,
        "correctness_kappa": category_kappa(human_c, judge_c),
        "judge_lower": sum(j < h for h, j in zip(human_c, judge_c, strict=True)),
        "judge_higher": sum(j > h for h, j in zip(human_c, judge_c, strict=True)),
        "correctness_mean_gap": sum(j - h for h, j in zip(human_c, judge_c, strict=True)) / n,
    }


def load_labels(path: Path) -> list[dict[str, object]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    labels: list[dict[str, object]] = data["labels"] if isinstance(data, dict) else data
    return [lab for lab in labels if lab.get("correctness") and lab.get("faithful") is not None]
