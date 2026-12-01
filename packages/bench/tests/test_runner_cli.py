import json
from collections.abc import Sequence
from pathlib import Path

from pagerless_bench.cli import main
from pagerless_bench.runner import RunReport, run_retrieval_eval
from pagerless_bench.schema import load_golden_set

ROOT = Path(__file__).parent.parent
SEED = ROOT / "tests" / "fixtures" / "seed.jsonl"


class OracleRetriever:
    """Returns the gold docs first: every metric should be perfect."""

    def __init__(self, gold: dict[str, list[str]]) -> None:
        self.gold = gold

    def retrieve(self, query: str, k: int) -> Sequence[str]:
        return [*self.gold.get(query, []), "noise-1", "noise-2"][:k]


def test_oracle_run_is_perfect(tmp_path: Path) -> None:
    items = load_golden_set(SEED)
    gold = {
        it.question: [s.doc_id for s in sorted(it.sources, key=lambda s: -s.relevance)]
        for it in items
    }
    report = run_retrieval_eval(items, OracleRetriever(gold), run_id="t")
    assert report.n_items == 4 and report.n_skipped_unanswerable == 1
    assert report.metrics["mrr"] == 1.0
    assert report.metrics["recall@10"] == 1.0
    assert report.metrics["ndcg@10"] == 1.0
    assert "retrieval_latency_p95_ms" in report.metrics
    out = tmp_path / "run.json"
    report.write(out)
    assert RunReport.load_metrics(out)["mrr"] == 1.0


def test_cli_validate_ok(capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["validate", str(SEED)]) == 0
    assert "5 items OK" in capsys.readouterr().out


def test_cli_gate_fails_on_regression(tmp_path: Path) -> None:
    def write(name: str, m: dict[str, float]) -> Path:
        p = tmp_path / name
        p.write_text(json.dumps({"metrics": m}))
        return p

    base = {"recall@5": 0.95, "mrr": 0.9, "ndcg@10": 0.9, "retrieval_latency_p95_ms": 10}
    cur = {**base, "recall@5": 0.9}
    cfg = str(ROOT / "configs" / "copilot-retrieval.yaml")
    assert (
        main(
            [
                "gate",
                "--run",
                str(write("c.json", base)),
                "--baseline",
                str(write("b.json", base)),
                "--config",
                cfg,
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "gate",
                "--run",
                str(write("c2.json", cur)),
                "--baseline",
                str(write("b2.json", base)),
                "--config",
                cfg,
            ]
        )
        == 1
    )
