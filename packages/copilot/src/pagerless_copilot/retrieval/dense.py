"""Dense search: embeddings stored in an embedded LanceDB table (no server).

At a few thousand chunks LanceDB does an exact (flat) scan, which is both fast enough
(single-digit ms) and free of ANN recall loss. An IVF-PQ index only pays off at ~100k+
rows; see docs/adr/0003-copilot-retrieval-stack.md.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import lancedb

from pagerless_copilot.retrieval.embed import Embedder
from pagerless_copilot.retrieval.types import ScoredChunk
from pagerless_core import Chunk

TABLE = "chunks"
_META_FILE = "pagerless_index.json"


class EmbedderMismatchError(RuntimeError):
    """The index was built with a different embedding model than the one supplied."""


class DenseIndex:
    def __init__(self, table: Any, embedder: Embedder) -> None:
        self._table = table
        self._embedder = embedder

    @classmethod
    def build(cls, chunks: Iterable[Chunk], embedder: Embedder, directory: Path) -> DenseIndex:
        chunk_list = list(chunks)
        if not chunk_list:
            raise ValueError("cannot build a dense index over zero chunks")
        vectors = embedder.embed_documents([c.text for c in chunk_list])
        if vectors.shape != (len(chunk_list), embedder.dim):
            raise ValueError(f"embedder returned shape {vectors.shape}")
        rows = [
            {"chunk_id": c.chunk_id, "chunk": c.model_dump_json(), "vector": v.tolist()}
            for c, v in zip(chunk_list, vectors, strict=True)
        ]
        directory.mkdir(parents=True, exist_ok=True)
        db = lancedb.connect(str(directory))
        table = db.create_table(TABLE, data=rows, mode="overwrite")
        (directory / _META_FILE).write_text(
            json.dumps({"embedder": embedder.name, "dim": embedder.dim, "rows": len(rows)})
        )
        return cls(table, embedder)

    @classmethod
    def load(cls, directory: Path, embedder: Embedder) -> DenseIndex:
        meta = json.loads((directory / _META_FILE).read_text())
        if meta["embedder"] != embedder.name or meta["dim"] != embedder.dim:
            raise EmbedderMismatchError(
                f"index built with {meta['embedder']} ({meta['dim']}-d), "
                f"got {embedder.name} ({embedder.dim}-d); rebuild the index"
            )
        table = lancedb.connect(str(directory)).open_table(TABLE)
        return cls(table, embedder)

    def __len__(self) -> int:
        return int(self._table.count_rows())

    def search(self, query: str, k: int = 30) -> list[ScoredChunk]:
        vector = self._embedder.embed_query(query)
        rows = self._table.search(vector.tolist()).distance_type("cosine").limit(k).to_list()
        # LanceDB returns cosine *distance*; report similarity so higher is better.
        return [
            ScoredChunk(
                chunk=Chunk.model_validate_json(r["chunk"]), score=1.0 - float(r["_distance"])
            )
            for r in rows
        ]
