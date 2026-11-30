"""Hybrid retrieval: BM25 + dense candidates, RRF fusion, cross-encoder rerank."""

from pagerless_copilot.retrieval.bm25 import Bm25Index
from pagerless_copilot.retrieval.dense import DenseIndex, EmbedderMismatchError
from pagerless_copilot.retrieval.embed import Embedder
from pagerless_copilot.retrieval.fusion import reciprocal_rank_fusion
from pagerless_copilot.retrieval.pipeline import RetrievalConfig, Retriever
from pagerless_copilot.retrieval.rerank import Reranker, rerank
from pagerless_copilot.retrieval.types import Mode, RetrievalResult, ScoredChunk

__all__ = [
    "Bm25Index",
    "DenseIndex",
    "Embedder",
    "EmbedderMismatchError",
    "Mode",
    "Reranker",
    "RetrievalConfig",
    "RetrievalResult",
    "Retriever",
    "ScoredChunk",
    "reciprocal_rank_fusion",
    "rerank",
]
