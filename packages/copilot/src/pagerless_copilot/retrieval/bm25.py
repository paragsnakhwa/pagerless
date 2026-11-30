"""Lexical search with bm25s (in process, no server)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from pathlib import Path

import bm25s
import Stemmer

from pagerless_copilot.retrieval.types import ScoredChunk
from pagerless_core import Chunk

_CHUNKS_FILE = "chunks.jsonl"


class Bm25Index:
    """BM25 (Lucene variant) over chunk text, English stopwords and Snowball stemming."""

    def __init__(self, chunks: Sequence[Chunk], retriever: bm25s.BM25) -> None:
        self._chunks = list(chunks)
        self._retriever = retriever
        self._stemmer = Stemmer.Stemmer("english")

    @classmethod
    def build(cls, chunks: Iterable[Chunk], *, k1: float = 1.5, b: float = 0.75) -> Bm25Index:
        chunk_list = list(chunks)
        if not chunk_list:
            raise ValueError("cannot build a BM25 index over zero chunks")
        stemmer = Stemmer.Stemmer("english")
        tokens = bm25s.tokenize(
            [c.text for c in chunk_list], stopwords="en", stemmer=stemmer, show_progress=False
        )
        retriever = bm25s.BM25(k1=k1, b=b)
        retriever.index(tokens, show_progress=False)
        return cls(chunk_list, retriever)

    def __len__(self) -> int:
        return len(self._chunks)

    def search(self, query: str, k: int = 30) -> list[ScoredChunk]:
        k = min(k, len(self._chunks))
        tokens = bm25s.tokenize([query], stopwords="en", stemmer=self._stemmer, show_progress=False)
        if not tokens.vocab:  # query made only of stopwords / punctuation
            return []
        ids, scores = self._retriever.retrieve(tokens, k=k, show_progress=False)
        return [
            ScoredChunk(chunk=self._chunks[int(i)], score=float(s))
            for i, s in zip(ids[0], scores[0], strict=True)
            if float(s) > 0.0
        ]

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._retriever.save(str(directory))
        with (directory / _CHUNKS_FILE).open("w") as f:
            for c in self._chunks:
                f.write(c.model_dump_json() + "\n")

    @classmethod
    def load(cls, directory: Path) -> Bm25Index:
        retriever = bm25s.BM25.load(str(directory))
        with (directory / _CHUNKS_FILE).open() as f:
            chunks = [Chunk.model_validate(json.loads(line)) for line in f if line.strip()]
        return cls(chunks, retriever)
