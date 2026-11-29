import pytest

from pagerless_copilot.ingest.chunker import ChunkConfig, approx_tokens, chunk_document
from pagerless_copilot.ingest.documents import CorpusDocument


def make_doc(body: str, doc_id: str = "runbook-postgres-disk-full") -> CorpusDocument:
    return CorpusDocument(
        doc_id=doc_id,
        title="Postgres disk full",
        body=body,
        source_url="https://example.org/x",
        license="MIT",
        attribution="test",
        source_repo="test",
        source_path="x.md",
        source_version="abc",
    )


def para(words: int, word: str = "word") -> str:
    return " ".join([word] * words)


def test_each_section_becomes_a_chunk_with_context_prefix() -> None:
    body = f"## Meaning\n\n{para(60)}\n\n## Mitigation\n\n{para(60)}"
    chunks = chunk_document(make_doc(body))
    assert [c.section for c in chunks] == ["meaning", "mitigation"]
    assert chunks[1].chunk_id == "runbook-postgres-disk-full#mitigation"
    assert chunks[1].section_path == ("Postgres disk full", "Mitigation")
    assert chunks[1].text.startswith("Postgres disk full > Mitigation\n\n## Mitigation")
    assert chunks[1].citation().render() == "[runbook-postgres-disk-full#mitigation]"


def test_intro_text_gets_intro_anchor() -> None:
    chunks = chunk_document(make_doc(f"{para(80)}\n\n## Next\n\n{para(80)}"))
    assert chunks[0].section == "intro"
    assert chunks[0].section_path == ("Postgres disk full",)


def test_tiny_sections_merge_into_the_next() -> None:
    body = f"## Impact\n\nNone.\n\n## Diagnosis\n\n{para(80)}"
    chunks = chunk_document(make_doc(body))
    assert len(chunks) == 1
    assert chunks[0].section == "impact"
    assert "## Diagnosis" in chunks[0].text


def test_tiny_trailing_section_folds_back() -> None:
    body = f"## Diagnosis\n\n{para(80)}\n\n## See also\n\nlink"
    chunks = chunk_document(make_doc(body))
    assert len(chunks) == 1
    assert chunks[0].text.endswith("link")


def test_duplicate_headings_get_unique_anchors() -> None:
    body = f"# Step\n\n{para(80)}\n\n# Step\n\n{para(80)}"
    assert [c.section for c in chunk_document(make_doc(body))] == ["step", "step-2"]


def test_long_section_splits_on_blocks_and_keeps_code_whole() -> None:
    code = "```sql\n" + "\n\n".join(f"select {i};" for i in range(40)) + "\n```"
    body = "## Diagnosis\n\n" + "\n\n".join([para(150), para(150), code, para(150)])
    cfg = ChunkConfig(max_tokens=400)
    chunks = chunk_document(make_doc(body), cfg)
    assert len(chunks) > 1
    assert [c.chunk_id.rsplit("#", 1)[1] for c in chunks][:2] == ["diagnosis-1", "diagnosis-2"]
    assert all(c.section == "diagnosis" for c in chunks)
    holding_code = [c for c in chunks if "```sql" in c.text]
    assert len(holding_code) == 1
    assert holding_code[0].text.count("```") == 2


def test_short_last_block_overlaps_into_next_chunk() -> None:
    body = "## Steps\n\n" + "\n\n".join([para(300), "Short bridge.", para(300)])
    chunks = chunk_document(make_doc(body), ChunkConfig(max_tokens=400, overlap_tokens=60))
    assert len(chunks) == 2
    assert "Short bridge." in chunks[0].text and "Short bridge." in chunks[1].text


def test_oversized_single_block_is_hard_split() -> None:
    log = "\n".join(f"2024-01-01T00:00:{i:02d} ERROR connection refused" for i in range(200))
    chunks = chunk_document(make_doc(f"## Logs\n\n{log}"), ChunkConfig(max_tokens=200))
    assert len(chunks) > 1
    prefix = len("Postgres disk full > Logs\n\n")
    assert all(approx_tokens(c.text[prefix:]) <= 200 for c in chunks)


@pytest.mark.parametrize("body", ["", "   \n\n "])
def test_empty_body_has_no_chunks(body: str) -> None:
    assert chunk_document(make_doc(body)) == []


def test_postmortem_doc_ids_are_accepted() -> None:
    chunks = chunk_document(make_doc(para(80), doc_id="pm-wikimedia-etcd-mirror-2024-02"))
    assert chunks[0].doc_id == "pm-wikimedia-etcd-mirror-2024-02"
