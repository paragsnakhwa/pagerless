"""Retrieval metrics on a small dev query set.

Provisional: Bench owns the 50-item golden set and the shared metric code. These are the
standard document-level definitions (binary relevance) so numbers will carry over.
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.types import Mode


@dataclass(frozen=True, slots=True)
class DevQuery:
    id: str
    query: str
    relevant: tuple[str, ...]
    kind: str

    @property
    def answerable(self) -> bool:
        return bool(self.relevant)


def load_queries(path: Path) -> list[DevQuery]:
    out = []
    for line in path.read_text().splitlines():
        if line.strip():
            d = json.loads(line)
            out.append(DevQuery(d["id"], d["query"], tuple(d["relevant"]), d["kind"]))
    return out


def recall_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    if not relevant:
        raise ValueError("recall is undefined without relevant docs")
    return len(set(ranked[:k]) & set(relevant)) / len(set(relevant))


def reciprocal_rank(ranked: Sequence[str], relevant: Sequence[str]) -> float:
    rel = set(relevant)
    for i, d in enumerate(ranked, start=1):
        if d in rel:
            return 1.0 / i
    return 0.0


def ndcg_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    rel = set(relevant)
    if not rel:
        raise ValueError("nDCG is undefined without relevant docs")
    dcg = sum(1.0 / math.log2(i + 1) for i, d in enumerate(ranked[:k], start=1) if d in rel)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(rel), k) + 1))
    return dcg / ideal


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    idx = min(len(s) - 1, max(0, math.ceil(q / 100 * len(s)) - 1))
    return s[idx]


@dataclass(frozen=True, slots=True)
class ModeReport:
    mode: Mode
    n_answerable: int
    recall_at_5: float
    mrr: float
    ndcg_at_10: float
    p50_ms: float
    p95_ms: float
    top_scores_answerable: tuple[float, ...]
    top_scores_unanswerable: tuple[float, ...]
    misses: tuple[str, ...]
    """Ids of answerable queries with no relevant doc in the top 5."""


def evaluate(
    retriever: Retriever, queries: Sequence[DevQuery], mode: Mode, depth: int = 30
) -> ModeReport:
    """Rank `depth` chunks per query, collapse to documents, score at document level."""
    recalls, rrs, ndcgs, latencies = [], [], [], []
    top_ans, top_unans, misses = [], [], []
    for q in queries:
        result = retriever.retrieve(q.query, mode, k=depth)
        latencies.append(result.timings_ms["total"])
        top = result.top_score if result.top_score is not None else float("-inf")
        if not q.answerable:
            top_unans.append(top)
            continue
        top_ans.append(top)
        docs = result.doc_ids()
        r5 = recall_at_k(docs, q.relevant, 5)
        recalls.append(r5)
        rrs.append(reciprocal_rank(docs, q.relevant))
        ndcgs.append(ndcg_at_k(docs, q.relevant, 10))
        if r5 == 0.0:
            misses.append(q.id)
    return ModeReport(
        mode=mode,
        n_answerable=len(recalls),
        recall_at_5=statistics.fmean(recalls),
        mrr=statistics.fmean(rrs),
        ndcg_at_10=statistics.fmean(ndcgs),
        p50_ms=percentile(latencies, 50),
        p95_ms=percentile(latencies, 95),
        top_scores_answerable=tuple(top_ans),
        top_scores_unanswerable=tuple(top_unans),
        misses=tuple(misses),
    )


def abstention_at(report: ModeReport, threshold: float) -> tuple[float, float]:
    """(share of unanswerable queries abstained on, share of answerable wrongly abstained)."""
    un = report.top_scores_unanswerable
    an = report.top_scores_answerable
    correct = sum(s < threshold for s in un) / len(un) if un else float("nan")
    false = sum(s < threshold for s in an) / len(an) if an else float("nan")
    return correct, false


def markdown_table(reports: Sequence[ModeReport]) -> str:
    lines = [
        "| Config | recall@5 | MRR | nDCG@10 | p50 ms | p95 ms | missed (r@5 = 0) |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        lines.append(
            f"| {r.mode.value} | {r.recall_at_5:.3f} | {r.mrr:.3f} | {r.ndcg_at_10:.3f} "
            f"| {r.p50_ms:.1f} | {r.p95_ms:.1f} | {len(r.misses)}/{r.n_answerable} |"
        )
    return "\n".join(lines)
