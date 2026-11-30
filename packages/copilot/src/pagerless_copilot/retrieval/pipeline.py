"""The retrieval pipeline: BM25 and dense candidates -> RRF -> cross-encoder -> top k."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from pagerless_copilot.retrieval.bm25 import Bm25Index
from pagerless_copilot.retrieval.dense import DenseIndex
from pagerless_copilot.retrieval.embed import Embedder
from pagerless_copilot.retrieval.fusion import DEFAULT_K, reciprocal_rank_fusion
from pagerless_copilot.retrieval.rerank import Reranker, rerank
from pagerless_copilot.retrieval.types import Mode, RetrievalResult, ScoredChunk
from pagerless_core import Chunk
from pagerless_core.tracing import Attrs, SpanKind, hits_attributes, set_attributes, span


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    candidates: int = 30
    """How many chunks each retriever contributes, and how many the reranker sees."""
    keep: int = 5
    """How many chunks go to the answer step."""
    rrf_k: int = DEFAULT_K


class Retriever:
    def __init__(
        self,
        bm25: Bm25Index,
        dense: DenseIndex | None,
        reranker: Reranker | None = None,
        config: RetrievalConfig | None = None,
    ) -> None:
        self.bm25 = bm25
        self.dense = dense
        self.reranker = reranker
        self.config = config or RetrievalConfig()

    @classmethod
    def build(
        cls,
        chunks: Iterable[Chunk],
        embedder: Embedder,
        index_dir: Path,
        reranker: Reranker | None = None,
        config: RetrievalConfig | None = None,
    ) -> Retriever:
        chunk_list = list(chunks)
        bm25 = Bm25Index.build(chunk_list)
        bm25.save(index_dir / "bm25")
        dense = DenseIndex.build(chunk_list, embedder, index_dir / "lancedb")
        return cls(bm25, dense, reranker, config)

    @classmethod
    def bm25_only(cls, chunks: Iterable[Chunk], config: RetrievalConfig | None = None) -> Retriever:
        """Keyword search only: no embedder, no torch, index built in memory in about a
        second. What the Kubernetes deployment runs to stay small (ADR 0012)."""
        return cls(Bm25Index.build(list(chunks)), None, None, config)

    @classmethod
    def load(
        cls,
        index_dir: Path,
        embedder: Embedder,
        reranker: Reranker | None = None,
        config: RetrievalConfig | None = None,
    ) -> Retriever:
        return cls(
            Bm25Index.load(index_dir / "bm25"),
            DenseIndex.load(index_dir / "lancedb", embedder),
            reranker,
            config,
        )

    def retrieve(
        self, query: str, mode: Mode = Mode.HYBRID_RERANK, k: int | None = None
    ) -> RetrievalResult:
        """Return the top `k` chunks (default `config.keep`) for `query` under `mode`.

        The non-rerank modes return their own top `k`, so all four modes are compared at
        the same depth.
        """
        if mode is Mode.HYBRID_RERANK and self.reranker is None:
            raise ValueError("hybrid_rerank needs a reranker")
        if mode is not Mode.BM25 and self.dense is None:
            raise ValueError(f"{mode.value} needs a dense index")
        dense = self.dense
        k = k or self.config.keep
        n = max(self.config.candidates, k)
        timings: dict[str, float] = {}
        t_start = time.perf_counter()

        def timed(
            stage: str, kind: SpanKind, fn: Callable[[], list[ScoredChunk]]
        ) -> list[ScoredChunk]:
            with span(f"copilot.{stage}", kind) as s:
                t0 = time.perf_counter()
                out = fn()
                timings[stage] = (time.perf_counter() - t0) * 1000
                set_attributes(s, _hit_attrs(out[:k]))
            return out

        R = SpanKind.RETRIEVER
        hits: list[ScoredChunk]
        with span("copilot.retrieve", R, {"pagerless.mode": mode.value, "pagerless.k": k}) as root:
            if mode is Mode.BM25:
                hits = timed("bm25", R, lambda: self.bm25.search(query, n))[:k]
            elif mode is Mode.DENSE:
                assert dense is not None
                hits = timed("dense", R, lambda: dense.search(query, n))[:k]
            else:
                assert dense is not None
                lexical = timed("bm25", R, lambda: self.bm25.search(query, n))
                semantic = timed("dense", R, lambda: dense.search(query, n))
                fused = timed(
                    "fuse",
                    SpanKind.CHAIN,
                    lambda: reciprocal_rank_fusion(
                        [lexical, semantic], k=self.config.rrf_k, limit=n
                    ),
                )
                if mode is Mode.HYBRID:
                    hits = fused[:k]
                else:
                    assert self.reranker is not None
                    reranker = self.reranker
                    hits = timed(
                        "rerank", SpanKind.RERANKER, lambda: rerank(reranker, query, fused, keep=k)
                    )
            set_attributes(root, _hit_attrs(hits))
        timings["total"] = (time.perf_counter() - t_start) * 1000
        return RetrievalResult(query=query, mode=mode, hits=tuple(hits), timings_ms=timings)


def _hit_attrs(hits: list[ScoredChunk]) -> Attrs:
    return hits_attributes(
        "pagerless.hits", [h.chunk.chunk_id for h in hits], [h.score for h in hits]
    )
