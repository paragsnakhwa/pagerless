import pytest

from pagerless_bench.agreement import cohens_kappa, compare, spearman


def test_kappa_perfect_and_chance() -> None:
    assert cohens_kappa([True, False, True, False], [True, False, True, False]) == 1.0
    assert cohens_kappa([True, True, False, False], [True, False, True, False]) == 0.0


def test_kappa_undefined_when_one_answer_only() -> None:
    assert cohens_kappa([True, True], [True, True]) is None


def test_kappa_known_value() -> None:
    # 20 items: both yes 15, both no 3, human yes/judge no 1, human no/judge yes 1
    h = [True] * 16 + [False] * 4
    j = [True] * 15 + [False] + [True] + [False] * 3
    assert cohens_kappa(h, j) == pytest.approx(0.6875)


def test_spearman_handles_ties_and_flat() -> None:
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3], [3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    assert spearman([1, 2, 2, 3], [1, 2, 3, 3]) == pytest.approx(0.8333, abs=1e-3)


def test_compare_joins_by_id() -> None:
    labels = [
        {"id": "a", "correctness": 5, "faithful": True, "abstained": False},
        {"id": "b", "correctness": 2, "faithful": False, "abstained": False},
        {"id": "c", "correctness": 4, "faithful": True, "abstained": True},
    ]
    rows = [
        {"id": "a", "correctness": 5, "faithfulness": 1.0, "abstained": False},
        {"id": "b", "correctness": 3, "faithfulness": 0.5, "abstained": False},
        {"id": "c", "correctness": 4, "faithfulness": 1.0, "abstained": True},
        {"id": "z", "correctness": 1, "faithfulness": 0.0, "abstained": False},
    ]
    out = compare(labels, rows)
    assert out["n"] == 3
    assert out["faithful_kappa"] == 1.0
    assert out["correctness_within_1"] == 1.0
    assert out["correctness_exact"] == pytest.approx(2 / 3)


def test_category_kappa_and_direction() -> None:
    from pagerless_bench.agreement import category_kappa

    assert category_kappa([5, 3, 5], [5, 3, 5]) == 1.0
    assert category_kappa([5, 5], [5, 5]) is None
    rows = [
        {"id": "a", "correctness": 3, "faithfulness": 1.0, "abstained": False},
        {"id": "b", "correctness": 5, "faithfulness": 1.0, "abstained": False},
    ]
    labels = [
        {"id": "a", "correctness": 5, "faithful": True, "abstained": False},
        {"id": "b", "correctness": 5, "faithful": True, "abstained": False},
    ]
    out = compare(labels, rows)
    assert (out["judge_lower"], out["judge_higher"]) == (1, 0)
