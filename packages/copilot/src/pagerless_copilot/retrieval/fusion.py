"""Reciprocal Rank Fusion, kept in our own code so it is explicit and tested.

RRF(d) = sum over rankings r of 1 / (k + rank_r(d)), with ranks starting at 1.
It ignores raw scores, which is the point: BM25 scores and cosine similarities are on
different scales, and rank-based fusion needs no calibration between them.
Reference: Cormack, Clarke and Buettcher, SIGIR 2009 (k = 60).
"""

from __future__ import annotations

from collections.abc import Sequence

from pagerless_copilot.retrieval.types import ScoredChunk

DEFAULT_K = 60


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[ScoredChunk]],
    *,
    k: int = DEFAULT_K,
    limit: int | None = None,
) -> list[ScoredChunk]:
    """Fuse several ranked lists of chunks into one, scored by RRF.

    Chunks are identified by ``chunk_id``. Ties are broken by best single rank, then by
    chunk id, so the output is deterministic.
    """
    if k < 1:
        raise ValueError("k must be >= 1")
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    chunks: dict[str, ScoredChunk] = {}
    for ranking in rankings:
        seen_here: set[str] = set()
        for rank, hit in enumerate(ranking, start=1):
            cid = hit.chunk.chunk_id
            if cid in seen_here:  # a list should not vote twice for one chunk
                continue
            seen_here.add(cid)
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
            best_rank[cid] = min(best_rank.get(cid, rank), rank)
            chunks.setdefault(cid, hit)
    order = sorted(scores, key=lambda c: (-scores[c], best_rank[c], c))
    if limit is not None:
        order = order[:limit]
    return [ScoredChunk(chunk=chunks[c].chunk, score=scores[c]) for c in order]
