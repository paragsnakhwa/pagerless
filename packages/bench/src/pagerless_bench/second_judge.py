"""A second opinion on the judge: re-grade a saved run with another model, plus plain rules.

The first judge (a Gemini model) grades answers written by a Gemini model, so it may share
the answerer's blind spots. This module re-grades the *same saved answers and contexts*
with a different judge model (no new answers are generated) and with checks that use no
model at all, then reports how much the graders agree:

* ``rejudge``: the same rubric and prompt as ``judge.py``, sent to another model.
* ``rule_checks``: abstention from the answer text, citation validity against the
  retrieved doc ids, and how much of the reference answer's wording the answer contains.
* ``judge_vs_judge``: agreement between two judged runs, reusing ``agreement.compare`` by
  treating the first judge as the "labels".
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from pagerless_bench.agreement import cohens_kappa, compare, spearman
from pagerless_bench.judge import (
    GeneratedAnswer,
    JudgeClient,
    JudgeParseError,
    RetrievedChunk,
    judge_answer,
)
from pagerless_bench.schema import GoldenItem

Row = Mapping[str, object]

_CITATION = re.compile(r"\[([a-z0-9][a-z0-9-]*)(?:#[^\]]*)?\]")
_ABSTAIN = re.compile(
    r"not in the (docs|documents|sources|provided)|(can ?not|can't|unable to) answer"
    r"|(do not|don't) (contain|cover|mention|have)|no (information|relevant)",
    re.IGNORECASE,
)
_WORD = re.compile(r"[a-z0-9][a-z0-9_.-]{3,}")
_STOP = frozenset(
    {
        "that", "this", "with", "from", "have", "when", "then", "they", "their", "there",
        "which", "what", "were", "been", "into", "will", "your", "also", "only", "more",
        "than", "should", "would", "could", "about", "after", "before", "because", "while",
    }
)  # fmt: skip


def _contexts(row: Row) -> list[Mapping[str, object]]:
    return cast(list[Mapping[str, object]], row.get("contexts") or [])


def rejudge_one(row: Row, item: GoldenItem, judge: JudgeClient) -> dict[str, object]:
    """Re-grade one saved answer. A reply that never parses is recorded as ``error``."""
    gen = GeneratedAnswer(
        item_id=item.id,
        answer=str(row["answer"]),
        contexts=[RetrievedChunk(str(c["doc_id"]), str(c["text"])) for c in _contexts(row)],
        cited_doc_ids=[],
    )
    base: dict[str, object] = {
        "id": item.id,
        "category": item.category.value,
        "answerable": item.is_answerable,
    }
    try:
        v = judge_answer(judge, item, gen)
    except JudgeParseError as exc:
        return {**base, "error": str(exc)[:200]}
    return {
        **base,
        "correctness": v.correctness,
        "faithfulness": v.faithfulness,
        "citation_accuracy": v.citation_accuracy,
        "abstained": v.abstained,
        "rationale": v.rationale,
    }


def rejudge(
    rows: Sequence[Row],
    golden: Mapping[str, GoldenItem],
    judge: JudgeClient,
    *,
    workers: int = 1,
    on_row: Callable[[dict[str, object]], None] | None = None,
) -> list[dict[str, object]]:
    """Re-grade each saved answer, ``workers`` at a time (a slow thinking model takes about
    a minute per answer). ``on_row`` sees each finished row, e.g. to checkpoint it."""

    def one(row: Row) -> dict[str, object]:
        out = rejudge_one(row, golden[str(row["id"])], judge)
        if on_row:
            on_row(out)
        return out

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, rows))


def _words(text: str) -> set[str]:
    return {w.strip(".-") for w in _WORD.findall(text.lower())} - _STOP


def rule_checks(row: Row, item: GoldenItem) -> dict[str, object]:
    """Checks that need no model. ``reference_overlap`` is the share of the reference
    answer's content words that appear in the answer: crude, but it can't be lenient."""
    answer = str(row["answer"])
    retrieved = {str(c["doc_id"]) for c in _contexts(row)}
    cited = _CITATION.findall(answer)
    ref = _words(item.reference_answer)
    return {
        "id": item.id,
        "abstained": bool(row.get("abstain_reason")) or bool(_ABSTAIN.search(answer)),
        "has_citation": bool(cited),
        "citations_valid": all(c in retrieved for c in cited),
        "reference_overlap": len(ref & _words(answer)) / len(ref) if ref else 0.0,
    }


def judge_vs_judge(first: Sequence[Row], second: Sequence[Row]) -> dict[str, float | int | None]:
    """Agreement of ``second`` with ``first`` on the items both graded.

    ``judge_lower`` / ``judge_higher`` count items where the second judge scored lower /
    higher than the first."""
    labels = [
        {
            "id": r["id"],
            "correctness": r["correctness"],
            "faithful": float(r["faithfulness"]) >= 1.0,  # type: ignore[arg-type]
            "abstained": bool(r["abstained"]),
        }
        for r in first
        if r.get("correctness") is not None
    ]
    graded = [r for r in second if r.get("correctness") is not None]
    return compare(labels, graded)


def overlap_vs_scores(
    rules: Sequence[Row], judged: Sequence[Row], *, answerable_only: bool = True
) -> float | None:
    """Spearman between the rule ``reference_overlap`` and a judge's correctness."""
    by_id = {str(r["id"]): r for r in judged if r.get("correctness") is not None}
    pairs = [
        (float(r["reference_overlap"]), float(by_id[str(r["id"])]["correctness"]))  # type: ignore[arg-type]
        for r in rules
        if str(r["id"]) in by_id
        and (not answerable_only or bool(by_id[str(r["id"])].get("answerable", True)))
    ]
    if len(pairs) < 2:
        return None
    return spearman([a for a, _ in pairs], [b for _, b in pairs])


def abstention_agreement(a: Sequence[Row], b: Sequence[Row]) -> dict[str, float | int | None]:
    """How often two graders agree on "did the answer refuse?", on items both graded."""
    by_id = {str(r["id"]): bool(r["abstained"]) for r in b}
    pairs = [(bool(r["abstained"]), by_id[str(r["id"])]) for r in a if str(r["id"]) in by_id]
    xs, ys = [x for x, _ in pairs], [y for _, y in pairs]
    return {
        "n": len(pairs),
        "agree": sum(x == y for x, y in pairs),
        "kappa": cohens_kappa(xs, ys),
    }
