"""Bench x Copilot wiring, with fakes: no models, no network."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest

from pagerless_bench.cli import main
from pagerless_bench.copilot import (
    CopilotDocRetriever,
    ModelJudge,
    abstention_sweep,
    answer_abstention_sweep,
    breakdown,
    run_answer_eval,
)
from pagerless_bench.runner import run_retrieval_eval
from pagerless_bench.schema import GoldenItem
from pagerless_copilot.answer import AnswerConfig
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.types import Mode, RetrievalResult, ScoredChunk
from pagerless_core import ChatMessage, Chunk, Completion


def _chunk(doc_id: str, n: int, text: str = "some text") -> Chunk:
    return Chunk(chunk_id=f"{doc_id}:{n}", doc_id=doc_id, section="s", text=text)


def _item(id_: str, category: str, sources: list[str], split: str = "dev") -> GoldenItem:
    return GoldenItem.model_validate(
        {
            "id": id_,
            "question": f"question for {id_}?",
            "reference_answer": "ref",
            "sources": [{"doc_id": d} for d in sources],
            "category": category,
            "split": split,
            "provenance": {"method": "llm_drafted", "created": "2026-11-30"},
        }
    )


ITEMS = [
    _item("a", "runbook_lookup", ["runbook-a-x"]),
    _item("b", "postmortem_fact", ["pm-b-x-2020-01"], split="test"),
    _item("u", "unanswerable", []),
]

# Ranked chunks per question: several chunks of one doc must count as one doc.
RANKINGS = {
    "question for a?": [("runbook-a-x", 5.0), ("runbook-a-x", 4.0), ("pm-z-y-2021-01", 1.0)],
    "question for b?": [("pm-z-y-2021-01", 3.0), ("pm-b-x-2020-01", 2.0)],
    "question for u?": [("pm-z-y-2021-01", -5.0)],
}


def fake_search(query: str, n: int) -> list[ScoredChunk]:
    return [ScoredChunk(_chunk(d, i), s) for i, (d, s) in enumerate(RANKINGS[query])][:n]


def test_adapter_collapses_chunks_to_docs_and_records_top_score() -> None:
    adapter = CopilotDocRetriever(fake_search)
    assert adapter.retrieve("question for a?", 10) == ["runbook-a-x", "pm-z-y-2021-01"]
    assert adapter.top_scores["question for a?"] == 5.0


def test_retrieval_run_breakdown_and_abstention() -> None:
    adapter = CopilotDocRetriever(fake_search)
    report = run_retrieval_eval(ITEMS, adapter, run_id="t")
    assert report.n_items == 2 and report.n_skipped_unanswerable == 1
    assert report.metrics["mrr"] == pytest.approx((1.0 + 0.5) / 2)

    by_split = breakdown(report, ITEMS, lambda it: it.split.value)
    assert by_split["dev"]["rr"] == 1.0 and by_split["test"]["rr"] == 0.5

    # Unanswerable top score -5 is caught at threshold 0; answerables (5, 3) are kept.
    (point,) = abstention_sweep(adapter, ITEMS, [0.0])
    assert point.unanswerable_caught == 1.0 and point.answerable_lost == 0.0


class FakeRetriever:
    def retrieve(self, query: str, mode: Mode = Mode.HYBRID_RERANK, k: int | None = None) -> Any:
        hits = tuple(fake_search(query, 5))
        return RetrievalResult(query, mode, hits, {"total": 10.0})


class ScriptedClient:
    """Answers cite the first retrieved doc; the judge returns a fixed verdict."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        self.calls.append(model)
        if model == "judge":
            text = json.dumps(
                {
                    "claims": [
                        {
                            "claim": "x",
                            "supported": True,
                            "cited_doc_id": "d",
                            "citation_supports": True,
                        },
                        {
                            "claim": "y",
                            "supported": False,
                            "cited_doc_id": None,
                            "citation_supports": None,
                        },
                    ],
                    "correctness": 4,
                    "abstained": False,
                }
            )
        else:
            text = "Do the thing [runbook-a-x#s]. Then check [pm-b-x-2020-01#s]."
        return Completion(
            text=text,
            model="m",
            input_tokens=100,
            output_tokens=10,
            latency_ms=50.0,
            cost_usd=0.001,
        )


def test_answer_eval_aggregates_judge_scores_and_cost() -> None:
    client = ScriptedClient()
    judge = ModelJudge(client)
    report = run_answer_eval(ITEMS, cast(Retriever, FakeRetriever()), client, judge, run_id="t")
    m = report.metrics
    assert m["faithfulness"] == 0.5 and m["citation_accuracy"] == 1.0
    assert m["correctness"] == 4.0
    # The unanswerable item's top score (-5) is below the -2.0 rerank threshold: abstains
    # before any model call, so 2 answer calls + 3 judge calls.
    assert m["abstention_rate"] == 1.0 and m["false_abstention_rate"] == 0.0
    assert client.calls.count("copilot-answer") == 2 and client.calls.count("judge") == 3
    assert m["usd_per_query"] == pytest.approx(0.002 / 3)
    assert m["judge_usd_total"] == pytest.approx(0.003)


def test_answers_command_skips_cleanly_without_a_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("PAGERLESS_PROVIDER", raising=False)
    assert main(["copilot-answers"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("SKIPPED") and "GEMINI_API_KEY" in out


def test_answer_sweep_replays_thresholds_from_an_ungated_run() -> None:
    client = ScriptedClient()
    report = run_answer_eval(
        ITEMS,
        cast(Retriever, FakeRetriever()),
        client,
        ModelJudge(client),
        run_id="t",
        answer_config=AnswerConfig(min_rerank_score=None),
    )
    # Ungated, every item reaches the model. For "u" the scripted citations aren't in the
    # retrieved set, so the citation check turns that answer into an abstention.
    assert client.calls.count("copilot-answer") == 3
    assert [r["answer_model"] for r in report.per_item] == ["m", "m", "m"]
    assert [r["top_score"] for r in report.per_item] == [5.0, 3.0, -5.0]
    off, high = answer_abstention_sweep(report, [None, 4.0])
    assert (off.abstention_rate, off.false_abstention_rate, off.correctness) == (1.0, 0.0, 4.0)
    # Threshold 4 also gates answerable "b" (top 3): it now abstains and scores 1.
    assert high.false_abstention_rate == 0.5 and high.correctness == pytest.approx(2.5)
