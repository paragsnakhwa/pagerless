from pathlib import Path

import pytest

from pagerless_copilot.ingest import iter_chunks, load_documents, verify_manifest
from pagerless_copilot.ingest.documents import CorpusDocument, write_document
from pagerless_copilot.ingest.manifest import read_manifest, write_manifest

CORPUS = Path(__file__).parents[4] / "corpus"


def sample(doc_id: str = "runbook-redis-oom") -> CorpusDocument:
    return CorpusDocument(
        doc_id=doc_id,
        title="Redis: out of memory",
        body="## Meaning\n\nRedis hit maxmemory.",
        source_url="https://example.org",
        license="MIT",
        attribution="Example",
        source_repo="https://example.org/r.git",
        source_path="redis.md",
        source_version="abc",
        published=None,
    )


def test_render_parse_roundtrip() -> None:
    doc = sample()
    assert CorpusDocument.parse(doc.render()) == doc


def test_write_rejects_bad_doc_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        write_document(tmp_path, sample("redis-oom"))


def test_manifest_detects_changes(tmp_path: Path) -> None:
    path = write_document(tmp_path, sample())
    write_document(tmp_path, sample("pm-acme-dns-2024-01"))
    entries = write_manifest(tmp_path)
    assert sorted(entries) == ["pm-acme-dns-2024-01", "runbook-redis-oom"]
    assert read_manifest(tmp_path) == entries
    assert verify_manifest(tmp_path) == []

    path.write_text(path.read_text() + "edited\n")
    write_document(tmp_path, sample("runbook-redis-extra"))
    (tmp_path / "postmortems" / "pm-acme-dns-2024-01.md").unlink()
    assert verify_manifest(tmp_path) == [
        "missing file for pm-acme-dns-2024-01",
        "not in manifest: runbook-redis-extra",
        "hash mismatch: runbook-redis-oom",
    ]


def test_file_name_must_match_doc_id(tmp_path: Path) -> None:
    (tmp_path / "runbooks").mkdir()
    (tmp_path / "runbooks" / "runbook-other.md").write_text(sample().render())
    with pytest.raises(ValueError, match="does not match"):
        list(load_documents(tmp_path))


# The committed corpus itself: these guard every PR that touches corpus/.


def test_committed_corpus_matches_manifest() -> None:
    assert verify_manifest(CORPUS) == []


def test_committed_corpus_sizes() -> None:
    docs = list(load_documents(CORPUS))
    runbooks = [d for d in docs if d.doc_type == "runbook"]
    assert 15 <= len(runbooks) <= 20
    assert all(d.license and d.source_url.startswith("https://") for d in docs)


def test_committed_corpus_chunks_are_unique_and_cover_every_doc() -> None:
    chunks = list(iter_chunks(CORPUS))
    assert len({c.chunk_id for c in chunks}) == len(chunks)
    docs = {d.doc_id for d in load_documents(CORPUS)}
    assert {c.doc_id for c in chunks} == docs
