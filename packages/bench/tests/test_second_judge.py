import json

import pytest

from pagerless_bench.schema import GoldenItem
from pagerless_bench.second_judge import (
    abstention_agreement,
    judge_vs_judge,
    overlap_vs_scores,
    rejudge,
    rule_checks,
)

ITEM = GoldenItem.model_validate(
    {
        "id": "q1",
        "question": "How do I drain a Kafka broker?",
        "reference_answer": "Move partition leadership off, check under-replicated partitions.",
        "sources": [{"doc_id": "rb-kafka"}],
        "category": "runbook_lookup",
        "provenance": {"method": "hand_written", "created": "2026-11-28"},
    }
)
ROW = {
    "id": "q1",
    "answer": "Move partition leadership off the broker [rb-kafka#drain].",
    "contexts": [{"doc_id": "rb-kafka", "text": "Move partition leadership off first."}],
    "abstain_reason": None,
}
VERDICT = {
    "claims": [
        {"claim": "x", "supported": True, "cited_doc_id": "rb-kafka", "citation_supports": True}
    ],
    "correctness": 4,
    "abstained": False,
    "rationale": "ok",
}


class Scripted:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0)


def test_rejudge_grades_saved_answer_with_saved_contexts() -> None:
    judge = Scripted([json.dumps(VERDICT)])
    (row,) = rejudge([ROW], {"q1": ITEM}, judge)
    assert row["correctness"] == 4 and row["faithfulness"] == 1.0 and row["answerable"]
    assert "Move partition leadership off first." in judge.prompts[0]  # context reached it


def test_rejudge_records_unparseable_reply_instead_of_crashing() -> None:
    (row,) = rejudge([ROW], {"q1": ITEM}, Scripted(["nope", "still nope"]))
    assert "error" in row and "correctness" not in row


def test_rule_checks() -> None:
    r = rule_checks(ROW, ITEM)
    assert r["has_citation"] and r["citations_valid"] and not r["abstained"]
    assert 0.3 < float(r["reference_overlap"]) < 1.0  # "under-replicated" etc. missing
    bad = {**ROW, "answer": "Not in the docs. See [rb-other]."}
    r = rule_checks(bad, ITEM)
    assert r["abstained"] and not r["citations_valid"]


def test_judge_vs_judge_counts_direction() -> None:
    first = [
        {"id": "a", "correctness": 5, "faithfulness": 1.0, "abstained": False},
        {"id": "b", "correctness": 3, "faithfulness": 1.0, "abstained": True},
        {"id": "c", "correctness": 2, "faithfulness": 0.5, "abstained": False},
    ]
    second = [
        {"id": "a", "correctness": 4, "faithfulness": 1.0, "abstained": False},
        {"id": "b", "error": "unparseable"},
        {"id": "c", "correctness": 2, "faithfulness": 1.0, "abstained": False},
    ]
    out = judge_vs_judge(first, second)
    assert out["n"] == 2 and out["judge_lower"] == 1 and out["judge_higher"] == 0


def test_abstention_agreement_and_overlap() -> None:
    a = [{"id": "a", "abstained": True}, {"id": "b", "abstained": False}]
    assert abstention_agreement(a, a) == {"n": 2, "agree": 2, "kappa": 1.0}
    rules = [{"id": i, "reference_overlap": o} for i, o in (("a", 0.1), ("b", 0.5), ("c", 0.9))]
    judged = [
        {"id": i, "correctness": c, "answerable": True} for i, c in (("a", 2), ("b", 3), ("c", 5))
    ]
    assert overlap_vs_scores(rules, judged) == pytest.approx(1.0)
