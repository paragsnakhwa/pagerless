import math

import pytest

from pagerless_copilot.evaluate import ndcg_at_k, percentile, recall_at_k, reciprocal_rank


def test_recall() -> None:
    assert recall_at_k(["a", "b", "c"], ["c", "z"], 3) == 0.5
    assert recall_at_k(["a", "b", "c"], ["c"], 2) == 0.0
    with pytest.raises(ValueError):
        recall_at_k(["a"], [], 1)


def test_reciprocal_rank() -> None:
    assert reciprocal_rank(["a", "b", "c"], ["b"]) == 0.5
    assert reciprocal_rank(["a"], ["z"]) == 0.0


def test_ndcg() -> None:
    assert ndcg_at_k(["a", "b"], ["a"], 10) == 1.0
    assert ndcg_at_k(["x", "a"], ["a"], 10) == pytest.approx(1 / math.log2(3))
    # two relevant docs at ranks 1 and 3
    expected = (1 + 1 / math.log2(4)) / (1 + 1 / math.log2(3))
    assert ndcg_at_k(["a", "x", "b"], ["a", "b"], 10) == pytest.approx(expected)


def test_percentile_nearest_rank() -> None:
    vals = [float(i) for i in range(1, 21)]
    assert percentile(vals, 95) == 19.0
    assert percentile(vals, 50) == 10.0
