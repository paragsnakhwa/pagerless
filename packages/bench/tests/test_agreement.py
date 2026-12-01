import math

from pagerless_bench.agreement import cohen_kappa, compare


def _h(i: str, c: int, faithful: bool = True, abstained: bool = False) -> dict:  # type: ignore[type-arg]
    return {"id": i, "correctness": c, "faithful": faithful, "abstained": abstained}


def _j(i: str, c: int, faith: float = 1.0, abstained: bool = False) -> dict:  # type: ignore[type-arg]
    return {"id": i, "correctness": c, "faithfulness": faith, "abstained": abstained}


def test_compare_counts() -> None:
    a = compare(
        [_h("a", 5), _h("b", 5), _h("c", 3), _h("d", 5, abstained=True)],
        [_j("a", 5), _j("b", 3), _j("c", 2), _j("d", 5, abstained=False)],
    )
    assert (a.n, a.exact, a.within_one) == (4, 2, 3)
    assert (a.judge_lower, a.judge_higher) == (2, 0)
    assert a.abstain_agree == 3 and a.faithful_agree == 4
    assert [d["id"] for d in a.disagreements] == ["b", "c", "d"]


def test_kappa_perfect_and_degenerate() -> None:
    assert cohen_kappa([1, 2, 1], [1, 2, 1]) == 1.0
    assert math.isnan(cohen_kappa([True, True], [True, True]))
