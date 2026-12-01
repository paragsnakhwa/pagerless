from pathlib import Path

from pagerless_triage.runbooks import RunbookSearch

CORPUS = Path(__file__).resolve().parents[3] / "corpus"


def test_bm25_over_the_real_corpus_finds_the_long_transaction_runbook() -> None:
    result = RunbookSearch.bm25(CORPUS).search("idle in transaction long running query", k=5)
    assert result.mode == "bm25"
    assert any("runbook-postgres-long-running-transaction" in h.citation for h in result.hits)
    assert all(h.citation.startswith("[") and h.citation.endswith("]") for h in result.hits)


def test_search_logs_each_query_with_the_docs_it_returned() -> None:
    runbooks = RunbookSearch.bm25(CORPUS)
    runbooks.search("idle in transaction long running query", k=5)
    [(query, docs)] = runbooks.log
    assert query == "idle in transaction long running query"
    assert "runbook-postgres-long-running-transaction" in docs
