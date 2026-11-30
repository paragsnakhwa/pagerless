from pathlib import Path

import pytest

from pagerless_copilot.retrieval.bm25 import Bm25Index
from pagerless_copilot.retrieval.dense import DenseIndex, EmbedderMismatchError
from pagerless_copilot.retrieval.embed import Embedder
from pagerless_copilot.retrieval.pipeline import RetrievalConfig, Retriever
from pagerless_copilot.retrieval.rerank import Reranker
from pagerless_copilot.retrieval.types import Mode
from pagerless_core import Chunk


def test_bm25_finds_keyword_match_and_stems(chunks: tuple[Chunk, ...]) -> None:
    idx = Bm25Index.build(chunks)
    hits = idx.search("containers restarting", k=3)  # "restart" in the text
    assert hits[0].chunk.doc_id == "runbook-kubernetes-pod-crashlooping"
    assert all(h.score > 0 for h in hits)


def test_bm25_stopword_only_query_returns_nothing(chunks: tuple[Chunk, ...]) -> None:
    assert Bm25Index.build(chunks).search("the and of", k=3) == []


def test_bm25_roundtrip(chunks: tuple[Chunk, ...], tmp_path: Path) -> None:
    idx = Bm25Index.build(chunks)
    idx.save(tmp_path)
    loaded = Bm25Index.load(tmp_path)
    assert len(loaded) == len(chunks)
    assert [h.chunk for h in loaded.search("etcd quorum")] == [
        h.chunk for h in idx.search("etcd quorum")
    ]


def test_bm25_rejects_empty_corpus() -> None:
    with pytest.raises(ValueError):
        Bm25Index.build([])


def test_dense_build_load_search(
    chunks: tuple[Chunk, ...], embedder: Embedder, tmp_path: Path
) -> None:
    DenseIndex.build(chunks, embedder, tmp_path)
    idx = DenseIndex.load(tmp_path, embedder)
    assert len(idx) == len(chunks)
    hits = idx.search("postgres transaction id wraparound vacuum", k=2)
    assert hits[0].chunk.doc_id == "runbook-postgres-xid-wraparound"
    assert hits[0].score >= hits[1].score
    assert -1.0 <= hits[1].score <= 1.0 + 1e-6


def test_dense_refuses_a_different_embedder(
    chunks: tuple[Chunk, ...], embedder: Embedder, tmp_path: Path
) -> None:
    DenseIndex.build(chunks, embedder, tmp_path)
    other = type(embedder)(dim=32, name="fake/other")  # type: ignore[call-arg]
    with pytest.raises(EmbedderMismatchError):
        DenseIndex.load(tmp_path, other)


def test_retriever_modes(
    chunks: tuple[Chunk, ...], embedder: Embedder, reranker: Reranker, tmp_path: Path
) -> None:
    cfg = RetrievalConfig(candidates=6, keep=3)
    r = Retriever.build(chunks, embedder, tmp_path, reranker, cfg)
    for mode in Mode:
        res = r.retrieve("etcd quorum lost kubernetes api read only", mode)
        assert 0 < len(res.hits) <= 3
        assert res.hits[0].chunk.doc_id == "runbook-etcd-insufficient-members", mode
        assert "total" in res.timings_ms
    assert "rerank" in r.retrieve("etcd", Mode.HYBRID_RERANK).timings_ms
    loaded = Retriever.load(tmp_path, embedder, reranker, cfg)
    assert (
        loaded.retrieve("etcd", Mode.HYBRID).doc_ids() == r.retrieve("etcd", Mode.HYBRID).doc_ids()
    )


def test_rerank_mode_requires_reranker(
    chunks: tuple[Chunk, ...], embedder: Embedder, tmp_path: Path
) -> None:
    r = Retriever.build(chunks, embedder, tmp_path)
    with pytest.raises(ValueError):
        r.retrieve("etcd", Mode.HYBRID_RERANK)


def test_bm25_only_retriever_needs_no_dense_index(chunks: tuple[Chunk, ...]) -> None:
    r = Retriever.bm25_only(chunks)
    hits = r.retrieve("containers restarting", Mode.BM25, k=2).hits
    assert hits[0].chunk.doc_id == "runbook-kubernetes-pod-crashlooping"
    for mode in (Mode.DENSE, Mode.HYBRID):
        with pytest.raises(ValueError, match="dense index"):
            r.retrieve("x", mode)
