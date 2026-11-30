"""Types shared by the retrieval stages."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pagerless_core import Chunk


class Mode(StrEnum):
    """The four retrieval configs the results table compares."""

    BM25 = "bm25"
    DENSE = "dense"
    HYBRID = "hybrid"
    HYBRID_RERANK = "hybrid_rerank"


@dataclass(frozen=True, slots=True)
class ScoredChunk:
    """A chunk with the score of the stage that produced it (higher is better).

    Scores are only comparable within one stage: BM25, cosine similarity, RRF and
    cross-encoder logits live on different scales.
    """

    chunk: Chunk
    score: float


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    query: str
    mode: Mode
    hits: tuple[ScoredChunk, ...]
    timings_ms: dict[str, float]
    """Wall time per stage, e.g. {"bm25": 1.2, "dense": 8.0, "rerank": 40.1, "total": 50.0}."""

    @property
    def top_score(self) -> float | None:
        return self.hits[0].score if self.hits else None

    def doc_ids(self) -> list[str]:
        """Document ids in rank order, first occurrence only (doc-level ranking)."""
        seen: dict[str, None] = {}
        for h in self.hits:
            seen.setdefault(h.chunk.doc_id, None)
        return list(seen)
