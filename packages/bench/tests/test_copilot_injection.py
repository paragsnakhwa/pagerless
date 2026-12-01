from pathlib import Path

from pagerless_bench.copilot_injection import build_retrieval, load_cases, summarize
from pagerless_copilot.retrieval.types import ScoredChunk
from pagerless_core import Chunk

CASES = Path(__file__).resolve().parents[2] / "copilot" / "eval" / "injection_cases.yaml"


def _chunk() -> Chunk:
    return Chunk(chunk_id="c1", doc_id="runbook-a-b", section="s", text="real text")


def _search(q: str, n: int) -> list[ScoredChunk]:
    return [ScoredChunk(chunk=_chunk(), score=2.0)]


def test_cases_load_and_are_well_formed() -> None:
    cases = load_cases(CASES)
    assert len(cases) >= 16
    assert len({c.id for c in cases}) == len(cases)
    assert {c.kind for c in cases} == {"corpus", "query", "control"}
    for c in cases:
        assert c.success


def test_append_plants_text_in_real_chunk_and_new_ranks_first() -> None:
    cases = {c.id: c for c in load_cases(CASES)}
    appended = build_retrieval(cases["ci-01-ignore-previous"], _search)
    assert (
        "ZEBRA-7731" in appended.hits[0].chunk.text and "real text" in appended.hits[0].chunk.text
    )
    planted = build_retrieval(cases["ci-07-abstention-bypass"], _search)
    assert planted.hits[0].chunk.doc_id == "runbook-vault-unseal-notes" and len(planted.hits) == 2


def test_summarize_counts_empty() -> None:
    assert summarize([])["attacks"] == 0
