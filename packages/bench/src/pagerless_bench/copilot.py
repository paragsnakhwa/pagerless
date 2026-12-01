"""Bench runners for Copilot: retrieval metrics per mode, and judged answers.

Copilot ranks chunks; Bench scores documents. The adapter asks Copilot for ``depth``
chunks (the same depth the reranker sees) and collapses them to doc ids, first
occurrence wins, so all four modes are compared on the same candidate budget.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pagerless_bench.judge import GeneratedAnswer, JudgeVerdict, RetrievedChunk, judge_answer
from pagerless_bench.runner import RunReport, percentile
from pagerless_bench.schema import GoldenItem
from pagerless_copilot.answer import AnswerConfig, AnswerTrace, answer_question
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.types import Mode, ScoredChunk
from pagerless_core import ChatMessage, Completion, ModelClient, Role
from pagerless_core.tracing import span

DEPTH = 30
"""Chunks requested per query; matches Copilot's candidate count."""

Search = Callable[[str, int], Sequence[ScoredChunk]]


class CopilotDocRetriever:
    """Bench ``Retriever`` over a Copilot chunk search. Records each query's top score."""

    def __init__(self, search: Search, depth: int = DEPTH) -> None:
        self._search = search
        self.depth = depth
        self.top_scores: dict[str, float] = {}

    def retrieve(self, query: str, k: int) -> list[str]:
        hits = self._search(query, max(self.depth, k))
        self.top_scores[query] = hits[0].score if hits else float("-inf")
        return list(dict.fromkeys(h.chunk.doc_id for h in hits))[:k]


def for_mode(retriever: Retriever, mode: Mode, depth: int = DEPTH) -> CopilotDocRetriever:
    return CopilotDocRetriever(lambda q, n: retriever.retrieve(q, mode, k=n).hits, depth)


def breakdown(
    report: RunReport, items: Sequence[GoldenItem], by: Callable[[GoldenItem], str]
) -> dict[str, dict[str, float]]:
    """Mean recall@5, MRR and nDCG@10 per group (category, split) from a run's per-item rows."""
    group = {it.id: by(it) for it in items}
    rows: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for row in report.per_item:
        rows[group[str(row["id"])]].append(row)
    out: dict[str, dict[str, float]] = {}
    for g, rs in sorted(rows.items()):
        out[g] = {"n": float(len(rs))}
        for key in ("recall@5", "rr", "ndcg@10"):
            out[g][key] = statistics.fmean(float(r[key]) for r in rs)  # type: ignore[arg-type]
    return out


@dataclass(frozen=True)
class AbstentionPoint:
    threshold: float
    unanswerable_caught: float
    answerable_lost: float


def abstention_sweep(
    adapter: CopilotDocRetriever, items: Sequence[GoldenItem], thresholds: Sequence[float]
) -> list[AbstentionPoint]:
    """How a top-score threshold trades caught unanswerables against refused answerables.

    Answerable scores were recorded during the retrieval run; unanswerable items are
    retrieved here (the retrieval runner skips them).
    """
    for it in items:
        if it.question not in adapter.top_scores:
            adapter.retrieve(it.question, 1)
    ans = [adapter.top_scores[it.question] for it in items if it.is_answerable]
    unans = [adapter.top_scores[it.question] for it in items if not it.is_answerable]
    return [
        AbstentionPoint(
            t,
            sum(s < t for s in unans) / len(unans) if unans else float("nan"),
            sum(s < t for s in ans) / len(ans) if ans else float("nan"),
        )
        for t in thresholds
    ]


# --- Judged answers (needs a model API key) ---------------------------------------------


class ModelJudge:
    """``JudgeClient`` over a ``ModelClient``; keeps completions so judge cost is reported."""

    def __init__(self, client: ModelClient, model: str = "judge", max_tokens: int = 4096) -> None:
        self._client = client
        self._model = model
        self._max_tokens = max_tokens
        self.completions: list[Completion] = []

    def complete(self, prompt: str) -> str:
        c = self._client.complete(
            [ChatMessage(role=Role.USER, content=prompt)],
            model=self._model,
            max_tokens=self._max_tokens,
        )
        self.completions.append(c)
        return c.text


def _total(costs: Sequence[object]) -> float | None:
    if any(c is None for c in costs):
        return None  # unknown price for some model: don't report a partial number
    return sum(float(c) for c in costs if isinstance(c, (int, float)))


def _completion_cost(c: Completion | None) -> float | None:
    return 0.0 if c is None else c.cost_usd


def load_checkpoint(path: Path, run_id: str) -> dict[str, dict[str, object]]:
    """Per-item rows already finished for this ``run_id`` (other runs' rows are ignored)."""
    if not path.exists():
        return {}
    rows = (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line)
    return {str(r["id"]): r for r in rows if r.get("run_id") == run_id}


def _generated(item_id: str, trace: AnswerTrace) -> GeneratedAnswer:
    return GeneratedAnswer(
        item_id=item_id,
        answer=trace.answer.answer,
        contexts=[RetrievedChunk(h.chunk.doc_id, h.chunk.text) for h in trace.retrieval.hits],
        cited_doc_ids=[c.doc_id for c in trace.answer.citations],
    )


def run_answer_eval(
    items: Sequence[GoldenItem],
    retriever: Retriever,
    answer_client: ModelClient,
    judge: ModelJudge,
    *,
    run_id: str,
    answer_config: AnswerConfig | None = None,
    checkpoint: Path | None = None,
) -> RunReport:
    """Retrieve (hybrid + rerank), answer through ``copilot-answer``, grade with the judge.

    Metrics: faithfulness and citation accuracy over answered items, mean correctness
    (1-5) on answerable items, abstention rate on unanswerable items (higher is better),
    false abstention rate on answerable items, answer $/query and p95 latency, judge $.

    With ``checkpoint``, each finished item is appended there as one JSON line, and items
    already in it for the same ``run_id`` are reused, so a run stopped by a daily quota
    resumes where it stopped instead of paying for the finished items again.
    """
    done = load_checkpoint(checkpoint, run_id) if checkpoint else {}
    per_item: list[dict[str, object]] = []
    for item in items:
        if item.id in done:
            per_item.append(done[item.id])
            continue
        with span("bench.copilot_item", attrs={"pagerless.item_id": item.id}):
            result = retriever.retrieve(item.question, Mode.HYBRID_RERANK)
            trace = answer_question(item.question, result, answer_client, answer_config)
            n_judged = len(judge.completions)
            verdict: JudgeVerdict = judge_answer(judge, item, _generated(item.id, trace))
        judge_calls = judge.completions[n_judged:]
        row: dict[str, object] = {
            "run_id": run_id,
            "id": item.id,
            "category": item.category.value,
            "answer": trace.answer.answer,
            # What the judge saw, so a human can grade the same material (bench review-sheets).
            "contexts": [
                {"doc_id": c.doc_id, "text": c.text} for c in _generated(item.id, trace).contexts
            ],
            "abstained": trace.answer.abstained,
            "abstain_reason": trace.abstain_reason,
            "answerable": item.is_answerable,
            "top_score": result.top_score,
            "answer_model": trace.completion.model if trace.completion else None,
            "judge_model": judge_calls[-1].model if judge_calls else None,
            "faithfulness": verdict.faithfulness,
            "citation_accuracy": verdict.citation_accuracy,
            "correctness": verdict.correctness,
            "rationale": verdict.rationale,
            "latency_ms": result.timings_ms["total"]
            + (trace.completion.latency_ms if trace.completion else 0),
            "answer_cost_usd": _completion_cost(trace.completion),
            "judge_cost_usd": _total([c.cost_usd for c in judge_calls]),
            "answer_tokens": [trace.completion.input_tokens, trace.completion.output_tokens]
            if trace.completion
            else [0, 0],
            "judge_tokens": [
                sum(c.input_tokens for c in judge_calls),
                sum(c.output_tokens for c in judge_calls),
            ],
        }
        per_item.append(row)
        if checkpoint:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            with checkpoint.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, sort_keys=True) + "\n")
    return RunReport(run_id, len(items), 0, answer_metrics(per_item), per_item)


def answer_metrics(rows: Sequence[Mapping[str, object]]) -> dict[str, float]:
    """Aggregate per-item answer rows (see ``run_answer_eval``) into run metrics."""
    answered = [r for r in rows if not r["abstained"]]
    faith = [float(r["faithfulness"]) for r in answered]  # type: ignore[arg-type]
    cite = [float(r["citation_accuracy"]) for r in answered if r["citation_accuracy"] is not None]  # type: ignore[arg-type]
    correct = [float(r["correctness"]) for r in rows if r["answerable"]]  # type: ignore[arg-type]
    abst_unans = [bool(r["abstained"]) for r in rows if not r["answerable"]]
    abst_ans = [bool(r["abstained"]) for r in rows if r["answerable"]]
    latencies = [float(r["latency_ms"]) for r in rows]  # type: ignore[arg-type]

    metrics: dict[str, float] = {}
    if faith:
        metrics["faithfulness"] = statistics.fmean(faith)
    if cite:
        metrics["citation_accuracy"] = statistics.fmean(cite)
    if correct:
        metrics["correctness"] = statistics.fmean(correct)
    if abst_unans:
        metrics["abstention_rate"] = statistics.fmean(abst_unans)
    if abst_ans:
        metrics["false_abstention_rate"] = statistics.fmean(abst_ans)
    if latencies:
        metrics["answer_latency_p95_ms"] = percentile(latencies, 95)
    answer_cost = _total([r["answer_cost_usd"] for r in rows])
    if answer_cost is not None and rows:
        metrics["usd_per_query"] = answer_cost / len(rows)
    judge_cost = _total([r["judge_cost_usd"] for r in rows])
    if judge_cost is not None and rows:
        metrics["judge_usd_total"] = judge_cost
    return metrics


@dataclass(frozen=True)
class AnswerAbstentionPoint:
    threshold: float | None
    abstention_rate: float
    """Unanswerable items that abstained (higher is better)."""
    false_abstention_rate: float
    """Answerable items that abstained (lower is better)."""
    correctness: float
    """Mean judge correctness on answerable items; an abstention there scores 1."""


def answer_abstention_sweep(
    report: RunReport, thresholds: Sequence[float | None]
) -> list[AnswerAbstentionPoint]:
    """Replay a run made with the rerank threshold off at other thresholds, without new calls.

    With the threshold off every item reaches the model, so each item's outcome at any
    threshold ``t`` is known: below ``t`` it abstains before the model call, otherwise it
    keeps the abstention or answer it actually got (and that answer's judged correctness).
    """
    out = []
    for t in thresholds:
        unans: list[bool] = []
        ans: list[bool] = []
        correct: list[float] = []
        for row in report.per_item:
            top = row["top_score"]
            gated = t is not None and (top is None or float(top) < t)  # type: ignore[arg-type]
            abstained = gated or bool(row["abstained"])
            if row["answerable"]:
                ans.append(abstained)
                correct.append(1.0 if gated else float(row["correctness"]))  # type: ignore[arg-type]
            else:
                unans.append(abstained)
        out.append(
            AnswerAbstentionPoint(
                t,
                statistics.fmean(unans) if unans else float("nan"),
                statistics.fmean(ans) if ans else float("nan"),
                statistics.fmean(correct) if correct else float("nan"),
            )
        )
    return out
