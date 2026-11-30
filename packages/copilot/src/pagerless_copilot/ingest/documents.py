"""Normalized corpus documents: one Markdown file per document with YAML front matter.

Layout under the corpus directory:

    runbooks/<doc-id>.md
    postmortems/<doc-id>.md
    manifest.txt

Front matter keeps the provenance every citation needs: where the text came
from, at which version, and under which license.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from pagerless_core import doc_id_kind

from .markdown import split_front_matter

DocType = Literal["runbook", "postmortem"]
SUBDIRS: dict[DocType, str] = {"runbook": "runbooks", "postmortem": "postmortems"}


@dataclass(frozen=True, slots=True)
class CorpusDocument:
    doc_id: str
    title: str
    body: str
    """Markdown. The title is not repeated as a heading inside the body."""
    source_url: str
    """Human-readable page for citations."""
    license: str
    """SPDX identifier."""
    attribution: str
    source_repo: str
    source_path: str
    source_version: str
    """Git commit sha or wiki revision id the text was taken from."""
    published: str | None = None
    """ISO date (YYYY-MM-DD) when known."""

    @property
    def doc_type(self) -> DocType:
        return doc_id_kind(self.doc_id)

    def relpath(self) -> str:
        return f"{SUBDIRS[self.doc_type]}/{self.doc_id}.md"

    def render(self) -> str:
        meta = {
            "doc_id": self.doc_id,
            "title": self.title,
            "source_url": self.source_url,
            "license": self.license,
            "attribution": self.attribution,
            "source_repo": self.source_repo,
            "source_path": self.source_path,
            "source_version": self.source_version,
            "published": self.published,
        }
        front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=1000)
        return f"---\n{front}---\n\n{self.body.strip()}\n"

    @classmethod
    def parse(cls, text: str) -> CorpusDocument:
        meta, body = split_front_matter(text)
        missing = {"doc_id", "title", "source_url", "license"} - meta.keys()
        if missing:
            raise ValueError(f"front matter is missing {sorted(missing)}")
        published = meta.get("published")
        return cls(
            doc_id=str(meta["doc_id"]),
            title=str(meta["title"]),
            body=body.strip(),
            source_url=str(meta["source_url"]),
            license=str(meta["license"]),
            attribution=str(meta.get("attribution", "")),
            source_repo=str(meta.get("source_repo", "")),
            source_path=str(meta.get("source_path", "")),
            source_version=str(meta.get("source_version", "")),
            published=str(published) if published is not None else None,
        )


def write_document(corpus_dir: Path, doc: CorpusDocument) -> Path:
    doc_id_kind(doc.doc_id)  # raises on a malformed id before anything is written
    path = corpus_dir / doc.relpath()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc.render(), encoding="utf-8")
    return path


def iter_document_paths(corpus_dir: Path) -> Iterator[Path]:
    for sub in SUBDIRS.values():
        yield from sorted((corpus_dir / sub).glob("*.md"))


def load_documents(corpus_dir: Path) -> Iterator[CorpusDocument]:
    """Yield every document in the corpus, runbooks first, each sorted by doc id."""
    for path in iter_document_paths(corpus_dir):
        doc = CorpusDocument.parse(path.read_text(encoding="utf-8"))
        if path.stem != doc.doc_id:
            raise ValueError(f"{path}: file name does not match doc_id {doc.doc_id!r}")
        yield doc
