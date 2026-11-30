"""Corpus ingestion for Copilot: pinned sources -> normalized Markdown -> `pagerless_core.Chunk`.

Indexing and retrieval live elsewhere in `pagerless_copilot`; they consume `iter_chunks`.
"""

from pagerless_copilot.ingest.chunker import ChunkConfig, chunk_document, iter_chunks
from pagerless_copilot.ingest.documents import CorpusDocument, load_documents
from pagerless_copilot.ingest.manifest import verify_manifest

__all__ = [
    "ChunkConfig",
    "CorpusDocument",
    "chunk_document",
    "iter_chunks",
    "load_documents",
    "verify_manifest",
]
