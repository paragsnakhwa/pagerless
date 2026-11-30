from fastapi.testclient import TestClient

from pagerless_copilot.answer import StubAnswerClient
from pagerless_copilot.retrieval.types import Mode, RetrievalResult, ScoredChunk
from pagerless_copilot.web import PAGE, create_app
from pagerless_core import Chunk


class FakeRetriever:
    def __init__(self, score: float) -> None:
        self.score = score

    def retrieve(self, query: str, mode: Mode, k: int = 5) -> RetrievalResult:
        chunk = Chunk(
            chunk_id="c1",
            doc_id="runbook-postgres-connections",
            section="diagnosis",
            section_path=("Postgres connections", "Diagnosis"),
            text="Check pg_stat_activity for idle in transaction sessions.",
        )
        return RetrievalResult(query, mode, (ScoredChunk(chunk, self.score),), {"total": 5.0})


def _client(score: float) -> TestClient:
    return TestClient(create_app(FakeRetriever(score), StubAnswerClient()))  # type: ignore[arg-type]


def test_page_and_health() -> None:
    c = _client(5.0)
    assert c.get("/").text == PAGE
    assert "innerHTML" not in PAGE
    assert c.get("/healthz").json() == {"status": "ok"}


def test_ask_returns_cited_answer_and_sources() -> None:
    d = _client(5.0).post("/ask", json={"question": "pool exhausted?"}).json()
    assert d["abstained"] is False
    assert d["citations"] == ["[runbook-postgres-connections#diagnosis]"]
    assert d["sources"][0]["cited"] is True


def test_ask_abstains_on_weak_retrieval() -> None:
    d = _client(-9.0).post("/ask", json={"question": "capital of France?"}).json()
    assert d["abstained"] is True and d["abstain_reason"] == "low_rerank_score"
    assert d["model"] is None


def test_empty_question_rejected() -> None:
    assert _client(5.0).post("/ask", json={"question": ""}).status_code == 422


def test_bm25_mode_skips_the_rerank_score_gate() -> None:
    """BM25 scores aren't rerank logits, so a low one must not trigger the abstention gate."""
    seen: list[Mode] = []

    class Recording(FakeRetriever):
        def retrieve(self, query: str, mode: Mode, k: int = 5) -> RetrievalResult:
            seen.append(mode)
            return super().retrieve(query, mode, k)

    app = create_app(Recording(-9.0), StubAnswerClient(), Mode.BM25)  # type: ignore[arg-type]
    d = TestClient(app).post("/ask", json={"question": "pool exhausted?"}).json()
    assert seen == [Mode.BM25]
    assert d["abstain_reason"] != "low_rerank_score"
