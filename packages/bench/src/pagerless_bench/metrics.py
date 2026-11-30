"""Retrieval metrics over ranked document ids.

All functions take:
  * ``ranked``: retrieved doc ids, best first (duplicates are collapsed, first wins)
  * ``relevant``: doc_id -> graded relevance (1..3); anything absent is irrelevant

Metrics are computed at the document level. Chunk-level scoring is a later option
(see DESIGN.md) once the Copilot chunking scheme settles.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import fmean


def _dedupe(ranked: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for d in ranked:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _check_k(k: int) -> None:
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")


def recall_at_k(ranked: Sequence[str], relevant: Mapping[str, int], k: int) -> float:
    """Fraction of relevant docs found in the top k. Undefined (raises) if none relevant."""
    _check_k(k)
    if not relevant:
        raise ValueError("recall is undefined with no relevant docs")
    top = set(_dedupe(ranked)[:k])
    return len(top & relevant.keys()) / len(relevant)


def precision_at_k(ranked: Sequence[str], relevant: Mapping[str, int], k: int) -> float:
    """Fraction of the top k that are relevant. Divides by k, not by len(retrieved)."""
    _check_k(k)
    top = _dedupe(ranked)[:k]
    return sum(1 for d in top if d in relevant) / k


def hit_rate_at_k(ranked: Sequence[str], relevant: Mapping[str, int], k: int) -> float:
    """1.0 if any relevant doc is in the top k, else 0.0."""
    _check_k(k)
    return 1.0 if any(d in relevant for d in _dedupe(ranked)[:k]) else 0.0


def reciprocal_rank(
    ranked: Sequence[str], relevant: Mapping[str, int], k: int | None = None
) -> float:
    """1 / rank of the first relevant doc (0 if none within the cutoff). Mean over items = MRR."""
    docs = _dedupe(ranked)
    if k is not None:
        _check_k(k)
        docs = docs[:k]
    for i, d in enumerate(docs, start=1):
        if d in relevant:
            return 1.0 / i
    return 0.0


def _dcg(gains: Sequence[int]) -> float:
    # Exponential gain (2^rel - 1) rewards putting the primary source first more than
    # linear gain does; this is the common IR convention.
    return sum(float(2**g - 1) / math.log2(i + 2) for i, g in enumerate(gains))


def ndcg_at_k(ranked: Sequence[str], relevant: Mapping[str, int], k: int) -> float:
    """Normalized DCG with graded relevance."""
    _check_k(k)
    if not relevant:
        raise ValueError("nDCG is undefined with no relevant docs")
    gains = [relevant.get(d, 0) for d in _dedupe(ranked)[:k]]
    ideal = sorted(relevant.values(), reverse=True)[:k]
    return _dcg(gains) / _dcg(ideal)


@dataclass(frozen=True)
class RetrievalScores:
    """Per-item scores at each configured k."""

    item_id: str
    recall: dict[int, float]
    precision: dict[int, float]
    hit_rate: dict[int, float]
    ndcg: dict[int, float]
    rr: float


def score_item(
    item_id: str, ranked: Sequence[str], relevant: Mapping[str, int], ks: Sequence[int]
) -> RetrievalScores:
    return RetrievalScores(
        item_id=item_id,
        recall={k: recall_at_k(ranked, relevant, k) for k in ks},
        precision={k: precision_at_k(ranked, relevant, k) for k in ks},
        hit_rate={k: hit_rate_at_k(ranked, relevant, k) for k in ks},
        ndcg={k: ndcg_at_k(ranked, relevant, k) for k in ks},
        rr=reciprocal_rank(ranked, relevant, max(ks)),
    )


@dataclass(frozen=True)
class RetrievalSummary:
    n: int
    metrics: dict[str, float] = field(default_factory=dict)  # e.g. {"recall@5": 0.82, "mrr": 0.71}


def summarize(scores: Sequence[RetrievalScores]) -> RetrievalSummary:
    """Macro-average across items. Flat metric names so the CI gate can address them."""
    if not scores:
        return RetrievalSummary(n=0)
    ks = sorted(scores[0].recall)
    out: dict[str, float] = {"mrr": fmean(s.rr for s in scores)}
    for k in ks:
        out[f"recall@{k}"] = fmean(s.recall[k] for s in scores)
        out[f"precision@{k}"] = fmean(s.precision[k] for s in scores)
        out[f"hit_rate@{k}"] = fmean(s.hit_rate[k] for s in scores)
        out[f"ndcg@{k}"] = fmean(s.ndcg[k] for s in scores)
    return RetrievalSummary(n=len(scores), metrics=out)
