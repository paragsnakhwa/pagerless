"""Retrieval latency per golden-set question, for the tracing-overhead table.

Run once with telemetry off and once on; each run is its own process because the global
tracer provider can be set only once.

    uv run python packages/copilot/eval/tracing_overhead.py
    export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
    uv run python packages/copilot/eval/tracing_overhead.py

Needs the index (`python -m pagerless_copilot build-index`) and the models extra.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.rerank import CrossEncoderReranker
from pagerless_copilot.retrieval.types import Mode
from pagerless_core.tracing import setup_telemetry, shutdown_telemetry

REPO = Path(__file__).resolve().parents[3]
REPEATS = {Mode.BM25: 10, Mode.HYBRID: 3, Mode.HYBRID_RERANK: 1}


def main() -> None:
    on = setup_telemetry("tracing-overhead")
    golden = REPO / "packages" / "bench" / "data" / "golden" / "v1.jsonl"
    questions = [json.loads(line)["question"] for line in golden.open() if line.strip()]
    retriever = Retriever.load(
        REPO / ".cache" / "copilot-index", SentenceTransformerEmbedder(), CrossEncoderReranker()
    )
    retriever.retrieve("warm up", Mode.HYBRID_RERANK)
    out: dict[str, object] = {"telemetry": on}
    for mode, reps in REPEATS.items():
        t = sorted(
            retriever.retrieve(q, mode).timings_ms["total"] for _ in range(reps) for q in questions
        )
        out[mode.value] = {
            "n": len(t),
            "p50_ms": round(statistics.median(t), 2),
            "p95_ms": round(t[int(0.95 * (len(t) - 1))], 2),
        }
    shutdown_telemetry()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
