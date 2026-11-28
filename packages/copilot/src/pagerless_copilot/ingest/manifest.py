"""Content-hash manifest: one `doc_id<TAB>sha256` line per document, sorted by doc id.

Golden sets are only valid against the manifest they were written for, so any
change to a corpus file must show up as a manifest diff.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .documents import iter_document_paths

MANIFEST_NAME = "manifest.txt"


def compute_manifest(corpus_dir: Path) -> dict[str, str]:
    return {
        p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in iter_document_paths(corpus_dir)
    }


def render_manifest(entries: dict[str, str]) -> str:
    return "".join(f"{doc_id}\t{digest}\n" for doc_id, digest in sorted(entries.items()))


def write_manifest(corpus_dir: Path) -> dict[str, str]:
    entries = compute_manifest(corpus_dir)
    (corpus_dir / MANIFEST_NAME).write_text(render_manifest(entries), encoding="utf-8")
    return entries


def read_manifest(corpus_dir: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in (corpus_dir / MANIFEST_NAME).read_text(encoding="utf-8").splitlines():
        if line.strip():
            doc_id, digest = line.split("\t")
            entries[doc_id] = digest
    return entries


def verify_manifest(corpus_dir: Path) -> list[str]:
    """Return human-readable problems; an empty list means the corpus matches its manifest."""
    expected, actual = read_manifest(corpus_dir), compute_manifest(corpus_dir)
    problems = [f"missing file for {d}" for d in sorted(expected.keys() - actual.keys())]
    problems += [f"not in manifest: {d}" for d in sorted(actual.keys() - expected.keys())]
    problems += [
        f"hash mismatch: {d}"
        for d in sorted(expected.keys() & actual.keys())
        if expected[d] != actual[d]
    ]
    return problems
