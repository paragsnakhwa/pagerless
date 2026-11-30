"""Cross-encoder reranking. Default: ms-marco-MiniLM-L-6-v2 (22M params, CPU-friendly).

A cross-encoder reads query and passage together, so it is far more accurate than the
bi-encoder but too slow to run over the whole corpus: it only sees the fused top-N.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from pagerless_copilot.retrieval.types import ScoredChunk

DEFAULT_RERANK_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"


@runtime_checkable
class Reranker(Protocol):
    @property
    def name(self) -> str: ...

    def score(self, query: str, passages: Sequence[str]) -> list[float]:
        """Relevance score per passage, higher is better."""
        ...


class CrossEncoderReranker:
    def __init__(self, model_name: str = DEFAULT_RERANK_MODEL, *, batch_size: int = 32) -> None:
        from sentence_transformers import CrossEncoder

        self._name = model_name
        self._model: Any = CrossEncoder(model_name)
        self._batch_size = batch_size

    @property
    def name(self) -> str:
        return self._name

    def score(self, query: str, passages: Sequence[str]) -> list[float]:
        if not passages:
            return []
        out = self._model.predict(
            [(query, p) for p in passages], batch_size=self._batch_size, show_progress_bar=False
        )
        return [float(s) for s in out]


def rerank(
    reranker: Reranker, query: str, candidates: Sequence[ScoredChunk], keep: int
) -> list[ScoredChunk]:
    """Re-score candidates with the reranker and keep the best `keep`, stable on ties."""
    scores = reranker.score(query, [c.chunk.text for c in candidates])
    order = sorted(range(len(candidates)), key=lambda i: (-scores[i], i))[:keep]
    return [ScoredChunk(chunk=candidates[i].chunk, score=scores[i]) for i in order]
