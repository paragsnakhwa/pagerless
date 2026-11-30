"""Copilot emits one trace per question: retrieve stages, answer, model call."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from pagerless_copilot.answer import AnswerConfig, StubAnswerClient, answer_question
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.types import Mode
from pagerless_core import Chunk
from pagerless_core.tracing import TracedModelClient, span


def _by_name(spans: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    return {s.name: s for s in spans.get_finished_spans()}


def _parent(s: ReadableSpan, by_name: dict[str, ReadableSpan]) -> str | None:
    if s.parent is None:
        return None
    return next(n for n, p in by_name.items() if p.context.span_id == s.parent.span_id)


def test_hybrid_rerank_emits_one_span_per_stage(
    chunks: tuple[Chunk, ...],
    embedder: Any,
    reranker: Any,
    tmp_path: Path,
    spans: InMemorySpanExporter,
) -> None:
    r = Retriever.build(chunks, embedder, tmp_path, reranker)
    spans.clear()
    result = r.retrieve("etcd quorum lost", Mode.HYBRID_RERANK, k=2)

    by_name = _by_name(spans)
    assert set(by_name) == {
        "copilot.retrieve",
        "copilot.bm25",
        "copilot.dense",
        "copilot.fuse",
        "copilot.rerank",
    }
    assert {s.context.trace_id for s in by_name.values()} == {
        by_name["copilot.retrieve"].context.trace_id
    }
    for stage in ("bm25", "dense", "fuse", "rerank"):
        assert _parent(by_name[f"copilot.{stage}"], by_name) == "copilot.retrieve"
        assert stage in result.timings_ms
    root = dict(by_name["copilot.retrieve"].attributes or {})
    assert root["pagerless.mode"] == "hybrid_rerank"
    assert list(root["pagerless.hits.ids"]) == [h.chunk.chunk_id for h in result.hits]  # type: ignore[arg-type]
    assert root["retrieval.documents.0.document.id"] == result.hits[0].chunk.chunk_id


def test_ask_trace_has_answer_and_model_call_under_one_root(
    chunks: tuple[Chunk, ...],
    embedder: Any,
    reranker: Any,
    tmp_path: Path,
    spans: InMemorySpanExporter,
) -> None:
    r = Retriever.build(chunks, embedder, tmp_path, reranker)
    spans.clear()
    with span("copilot.ask"):
        result = r.retrieve("etcd quorum lost", Mode.HYBRID_RERANK)
        trace = answer_question(
            "etcd quorum lost", result, TracedModelClient(StubAnswerClient()), AnswerConfig()
        )

    assert not trace.answer.abstained  # the stub cites the top source, which passes the check
    by_name = _by_name(spans)
    assert _parent(by_name["copilot.retrieve"], by_name) == "copilot.ask"
    assert _parent(by_name["copilot.answer"], by_name) == "copilot.ask"
    assert _parent(by_name["chat copilot-answer"], by_name) == "copilot.answer"
    llm = dict(by_name["chat copilot-answer"].attributes or {})
    assert llm["gen_ai.response.model"] == "stub"
    assert "pagerless.cost_usd" not in llm  # the stub has no price, so none is reported
    answer = dict(by_name["copilot.answer"].attributes or {})
    assert answer["pagerless.abstained"] is False
    assert answer["pagerless.model_called"] is True


def test_early_abstention_has_no_model_span(
    chunks: tuple[Chunk, ...],
    embedder: Any,
    reranker: Any,
    tmp_path: Path,
    spans: InMemorySpanExporter,
) -> None:
    r = Retriever.build(chunks, embedder, tmp_path, reranker)
    result = r.retrieve("etcd quorum lost", Mode.HYBRID_RERANK)
    spans.clear()
    trace = answer_question(
        "q", result, TracedModelClient(StubAnswerClient()), AnswerConfig(min_rerank_score=1e9)
    )

    assert trace.answer.abstained
    by_name = _by_name(spans)
    assert set(by_name) == {"copilot.answer"}
    attrs = dict(by_name["copilot.answer"].attributes or {})
    assert attrs["pagerless.abstain_reason"] == "low_rerank_score"
    assert attrs["pagerless.model_called"] is False
