import math

import pytest

from pagerless_bench.metrics import (
    hit_rate_at_k,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
    score_item,
    summarize,
)

REL = {"a": 3, "b": 1}


def test_recall_counts_relevant_in_top_k() -> None:
    assert recall_at_k(["x", "a", "y", "b"], REL, 2) == 0.5
    assert recall_at_k(["x", "a", "y", "b"], REL, 4) == 1.0


def test_duplicates_are_collapsed() -> None:
    assert recall_at_k(["a", "a", "b"], REL, 2) == 1.0
    assert precision_at_k(["a", "a"], REL, 2) == 0.5


def test_precision_divides_by_k() -> None:
    assert precision_at_k(["a"], REL, 5) == pytest.approx(0.2)


def test_hit_rate() -> None:
    assert hit_rate_at_k(["x", "y", "b"], REL, 2) == 0.0
    assert hit_rate_at_k(["x", "y", "b"], REL, 3) == 1.0


def test_reciprocal_rank_and_cutoff() -> None:
    assert reciprocal_rank(["x", "y", "a"], REL) == pytest.approx(1 / 3)
    assert reciprocal_rank(["x", "y", "a"], REL, k=2) == 0.0
    assert reciprocal_rank([], REL) == 0.0


def test_ndcg_perfect_and_swapped() -> None:
    assert ndcg_at_k(["a", "b"], REL, 2) == pytest.approx(1.0)
    swapped = ndcg_at_k(["b", "a"], REL, 2)
    expected = (1 + 7 / math.log2(3)) / (7 + 1 / math.log2(3))
    assert swapped == pytest.approx(expected)
    assert swapped < 1.0


def test_ndcg_zero_when_nothing_relevant_retrieved() -> None:
    assert ndcg_at_k(["x", "y"], REL, 2) == 0.0


@pytest.mark.parametrize("fn", [recall_at_k, ndcg_at_k])
def test_undefined_without_relevant(fn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        fn(["a"], {}, 1)


def test_bad_k() -> None:
    with pytest.raises(ValueError):
        recall_at_k(["a"], REL, 0)


def test_summarize_macro_average() -> None:
    s1 = score_item("q1", ["a", "b"], REL, [1, 5])
    s2 = score_item("q2", ["x", "a"], REL, [1, 5])
    summary = summarize([s1, s2])
    assert summary.n == 2
    assert summary.metrics["mrr"] == pytest.approx(0.75)
    assert summary.metrics["recall@1"] == pytest.approx(0.25)
    assert set(summary.metrics) >= {"recall@5", "ndcg@5", "precision@1", "hit_rate@5"}
    assert summarize([]).n == 0
