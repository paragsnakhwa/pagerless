import pytest

from pagerless_copilot.retrieval.fusion import reciprocal_rank_fusion
from pagerless_copilot.retrieval.types import ScoredChunk
from pagerless_core import Chunk


def sc(chunks: tuple[Chunk, ...], i: int, score: float = 1.0) -> ScoredChunk:
    return ScoredChunk(chunk=chunks[i], score=score)


def ids(hits: list[ScoredChunk]) -> list[str]:
    return [h.chunk.chunk_id for h in hits]


def test_rrf_rewards_agreement(chunks: tuple[Chunk, ...]) -> None:
    a = [sc(chunks, 0), sc(chunks, 1), sc(chunks, 2)]
    b = [sc(chunks, 2), sc(chunks, 0), sc(chunks, 3)]
    fused = reciprocal_rank_fusion([a, b], k=60)
    # chunk 0: 1/61 + 1/62; chunk 2: 1/63 + 1/61 -> 0 first, then 2.
    assert ids(fused)[:2] == [chunks[0].chunk_id, chunks[2].chunk_id]
    assert fused[0].score == pytest.approx(1 / 61 + 1 / 62)
    assert len(fused) == 4


def test_rrf_ignores_raw_scores(chunks: tuple[Chunk, ...]) -> None:
    a = [sc(chunks, 0, 1000.0), sc(chunks, 1, 999.0)]
    b = [sc(chunks, 1, 0.01), sc(chunks, 0, 0.001)]
    fused = reciprocal_rank_fusion([a, b])
    assert fused[0].score == pytest.approx(fused[1].score)
    # tie broken by best single rank, then chunk id: deterministic either way
    assert ids(fused) == sorted(ids(fused))


def test_rrf_counts_a_duplicate_once_per_list(chunks: tuple[Chunk, ...]) -> None:
    fused = reciprocal_rank_fusion([[sc(chunks, 0), sc(chunks, 0)]], k=1)
    assert fused[0].score == pytest.approx(1 / 2)


def test_rrf_limit_and_empty(chunks: tuple[Chunk, ...]) -> None:
    a = [sc(chunks, i) for i in range(5)]
    assert len(reciprocal_rank_fusion([a], limit=2)) == 2
    assert reciprocal_rank_fusion([[], []]) == []


def test_rrf_rejects_bad_k(chunks: tuple[Chunk, ...]) -> None:
    with pytest.raises(ValueError):
        reciprocal_rank_fusion([[sc(chunks, 0)]], k=0)
