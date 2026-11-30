"""The real golden set against the pinned corpus, and the gate against the committed baseline.

BM25 only: builds an in-memory index over the corpus in about a second, no model weights.
"""

from __future__ import annotations

from pathlib import Path

from pagerless_bench.copilot import CopilotDocRetriever
from pagerless_bench.gate import GateConfig, evaluate_gate
from pagerless_bench.runner import RunReport, run_retrieval_eval
from pagerless_bench.schema import Category, coverage_report, load_golden_set, read_manifest
from pagerless_copilot.ingest import iter_chunks
from pagerless_copilot.retrieval.bm25 import Bm25Index
from pagerless_core import Chunk

BENCH = Path(__file__).resolve().parents[1]
REPO = BENCH.parents[1]
GOLDEN = BENCH / "data" / "golden" / "v1.jsonl"
BASELINE = BENCH / "baselines" / "copilot-bm25.json"
CONFIG = BENCH / "configs" / "copilot-retrieval.yaml"


def _items() -> list:  # type: ignore[type-arg]
    return load_golden_set(GOLDEN, known_doc_ids=read_manifest(REPO / "corpus" / "manifest.txt"))


def test_golden_v1_matches_corpus_and_plan_mix() -> None:
    items = _items()
    cats = coverage_report(items)["category"]
    assert cats == {
        Category.RUNBOOK_LOOKUP: 20,
        Category.POSTMORTEM_FACT: 20,
        Category.SYMPTOM_TO_CAUSE: 16,
        Category.MULTI_HOP: 12,
        Category.UNANSWERABLE: 12,
    }
    assert coverage_report(items)["split"] == {"dev": 65, "test": 15}


def _gate_bm25(chunks: list[Chunk]) -> bool:
    adapter = CopilotDocRetriever(Bm25Index.build(chunks).search)
    run = run_retrieval_eval(_items(), adapter, run_id="test")
    # Latency is checked in CI against its own runner; here only quality metrics matter.
    metrics = {k: v for k, v in run.metrics.items() if "latency" not in k}
    config = GateConfig.from_yaml(CONFIG)
    config.rules = {k: r for k, r in config.rules.items() if "latency" not in k}
    return evaluate_gate(metrics, RunReport.load_metrics(BASELINE), config).passed


def test_gate_passes_unchanged_and_blocks_a_chunking_regression() -> None:
    chunks = list(iter_chunks(REPO / "corpus"))
    assert _gate_bm25(chunks)
    # Deliberate regression: drop the "title" line the chunker prefixes to every chunk.
    stripped = [c.model_copy(update={"text": c.text.split("\n", 1)[-1] or c.text}) for c in chunks]
    assert not _gate_bm25(stripped)
