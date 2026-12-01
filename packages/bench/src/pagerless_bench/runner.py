"""Run the retrieval eval over a golden set.

The retriever is a Protocol; ``pagerless_bench.copilot`` adapts Copilot's retrieval to it.

Tracing seam: every per-item step goes through ``Tracer.span``. Today the default is a
no-op. Later an OpenTelemetry-backed Tracer drops in without touching eval logic, and
the same span attributes (latency, tokens, cost) feed the dashboards.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import quantiles
from typing import Protocol

from pagerless_bench.metrics import RetrievalScores, score_item, summarize
from pagerless_bench.schema import GoldenItem

DEFAULT_KS: tuple[int, ...] = (1, 3, 5, 10)


class Retriever(Protocol):
    def retrieve(self, query: str, k: int) -> Sequence[str]:
        """Return doc ids, best first."""
        ...


class Tracer(Protocol):
    def span(
        self, name: str, attributes: Mapping[str, str | int | float]
    ) -> AbstractContextManager[None]: ...


class NoopTracer:
    @contextmanager
    def span(self, name: str, attributes: Mapping[str, str | int | float]) -> Iterator[None]:
        yield


@dataclass
class RunReport:
    run_id: str
    n_items: int
    n_skipped_unanswerable: int
    metrics: dict[str, float]
    per_item: list[dict[str, object]] = field(default_factory=list)

    def write(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2, sort_keys=True), encoding="utf-8")

    @staticmethod
    def load_metrics(path: Path) -> dict[str, float]:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data["metrics"].items()}


def run_retrieval_eval(
    items: Sequence[GoldenItem],
    retriever: Retriever,
    *,
    run_id: str,
    ks: Sequence[int] = DEFAULT_KS,
    tracer: Tracer | None = None,
) -> RunReport:
    tr: Tracer = tracer if tracer is not None else NoopTracer()
    k_max = max(ks)
    scores: list[RetrievalScores] = []
    latencies_ms: list[float] = []
    per_item: list[dict[str, object]] = []
    skipped = 0

    for item in items:
        # Unanswerable items have no relevant docs, so retrieval metrics are undefined.
        # They are scored by the judge's abstention check instead.
        if not item.is_answerable:
            skipped += 1
            continue
        with tr.span(
            "bench.retrieve", {"item_id": item.id, "category": item.category.value, "k": k_max}
        ):
            t0 = time.perf_counter()
            ranked = list(retriever.retrieve(item.question, k_max))
            latencies_ms.append((time.perf_counter() - t0) * 1000)
        s = score_item(item.id, ranked, item.relevance_map(), ks)
        scores.append(s)
        per_item.append(
            {
                "id": item.id,
                "category": item.category.value,
                "ranked": ranked,
                "rr": s.rr,
                **{f"recall@{k}": v for k, v in s.recall.items()},
                **{f"ndcg@{k}": v for k, v in s.ndcg.items()},
            }
        )

    metrics = summarize(scores).metrics
    if latencies_ms:
        metrics["retrieval_latency_p50_ms"] = percentile(latencies_ms, 50)
        metrics["retrieval_latency_p95_ms"] = percentile(latencies_ms, 95)
    return RunReport(run_id, len(scores), skipped, metrics, per_item)


def percentile(xs: Sequence[float], p: int) -> float:
    if len(xs) == 1:
        return xs[0]
    return quantiles(xs, n=100, method="inclusive")[p - 1]
