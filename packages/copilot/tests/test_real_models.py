"""End-to-end retrieval on the pinned corpus with real models. Downloads weights: slow."""

from pathlib import Path

import pytest

from pagerless_copilot.evaluate import evaluate, load_queries
from pagerless_copilot.ingest import iter_chunks
from pagerless_copilot.retrieval.types import Mode

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.slow
def test_hybrid_rerank_on_dev_set(tmp_path: Path) -> None:
    from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder
    from pagerless_copilot.retrieval.pipeline import Retriever
    from pagerless_copilot.retrieval.rerank import CrossEncoderReranker

    retriever = Retriever.build(
        iter_chunks(REPO / "corpus"),
        SentenceTransformerEmbedder(),
        tmp_path,
        CrossEncoderReranker(),
    )
    queries = load_queries(REPO / "packages" / "copilot" / "eval" / "dev_queries.jsonl")
    report = evaluate(retriever, queries, Mode.HYBRID_RERANK)
    assert report.recall_at_5 >= 0.9
