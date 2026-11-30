import json

import pytest

from pagerless_bench.judge import (
    GeneratedAnswer,
    JudgeParseError,
    JudgeVerdict,
    RetrievedChunk,
    build_prompt,
    judge_answer,
    parse_verdict,
)
from pagerless_bench.schema import Category, GoldenItem

ITEM = GoldenItem.model_validate(
    {
        "id": "q1",
        "question": "How do I drain a Kafka broker?",
        "reference_answer": "Move leadership off, check URP, controlled shutdown.",
        "sources": [{"doc_id": "rb-kafka"}],
        "category": "runbook_lookup",
        "provenance": {"method": "hand_written", "created": "2026-11-28"},
    }
)
GEN = GeneratedAnswer(
    item_id="q1",
    answer="Move leadership off the broker [rb-kafka]. Then reboot it.",
    contexts=[RetrievedChunk("rb-kafka", "Move partition leadership off the broker first.")],
    cited_doc_ids=["rb-kafka"],
)
VERDICT = {
    "claims": [
        {
            "claim": "Move leadership off",
            "supported": True,
            "cited_doc_id": "rb-kafka",
            "citation_supports": True,
        },
        {
            "claim": "Then reboot it",
            "supported": False,
            "cited_doc_id": None,
            "citation_supports": None,
        },
    ],
    "correctness": 3,
    "abstained": False,
    "rationale": "missing URP check",
}


class FakeJudge:
    def __init__(self, *outputs: str) -> None:
        self.outputs = list(outputs)
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.outputs.pop(0)


def test_verdict_scores() -> None:
    v = JudgeVerdict.model_validate(VERDICT)
    assert v.faithfulness == 0.5
    assert v.citation_accuracy == 1.0
    assert v.citation_coverage == 0.5


def test_empty_claims_is_faithful_and_citation_na() -> None:
    v = JudgeVerdict(correctness=5, abstained=True)
    assert v.faithfulness == 1.0
    assert v.citation_accuracy is None


def test_parse_tolerates_code_fence() -> None:
    raw = "Here you go:\n```json\n" + json.dumps(VERDICT) + "\n```"
    assert parse_verdict(raw).correctness == 3


def test_parse_rejects_garbage() -> None:
    with pytest.raises(JudgeParseError):
        parse_verdict("no json here")
    with pytest.raises(JudgeParseError):
        parse_verdict('{"correctness": 9, "abstained": false}')


def test_prompt_contains_context_and_unanswerable_note() -> None:
    p = build_prompt(ITEM, GEN)
    assert "[rb-kafka]" in p and ITEM.reference_answer in p
    assert "NOTE: the reference marks" not in p
    un = ITEM.model_copy(update={"category": Category.UNANSWERABLE, "sources": []})
    assert "NOTE: the reference marks this question as unanswerable" in build_prompt(un, GEN)


def test_judge_retries_once_on_bad_output() -> None:
    fake = FakeJudge("oops", json.dumps(VERDICT))
    assert judge_answer(fake, ITEM, GEN).correctness == 3
    assert len(fake.prompts) == 2


def test_judge_gives_up_after_retries() -> None:
    with pytest.raises(JudgeParseError):
        judge_answer(FakeJudge("a", "b"), ITEM, GEN, retries=1)
