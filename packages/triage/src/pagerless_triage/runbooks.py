"""``search_runbooks``: Copilot's retrieval over the pinned runbooks and postmortems.

Two modes. ``bm25`` builds a keyword index over the corpus in memory (about a second, no
model weights), so it works in CI and on the 8 GB Mac. ``hybrid_rerank`` loads Copilot's
prebuilt index plus the embedding and rerank models (needs the ``models`` extra).

The tool returns the top sections with their ``[doc-id#section]`` citations; writing the
cited answer is the agent's job, through ``ModelClient``, once it exists.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pagerless_triage.models import RunbookHit, RunbookResult

if TYPE_CHECKING:
    from pagerless_copilot.retrieval.types import ScoredChunk

DEFAULT_CORPUS = Path(
    os.environ.get("PAGERLESS_CORPUS_DIR") or Path(__file__).resolve().parents[4] / "corpus"
)
"""The repo's corpus; the Docker image copies it elsewhere and sets PAGERLESS_CORPUS_DIR."""
MAX_TEXT_CHARS = 1200

Search = Callable[[str, int], Sequence["ScoredChunk"]]


class RunbookSearch:
    def __init__(self, search: Search, mode: str) -> None:
        self._search = search
        self.mode = mode
        self.log: list[tuple[str, tuple[str, ...]]] = []
        """Every query and the doc ids it returned, so Bench can tell 'never retrieved' from
        'retrieved but not cited'. Callers clear it between runs."""

    @classmethod
    def bm25(cls, corpus_dir: Path = DEFAULT_CORPUS) -> RunbookSearch:
        """Keyword search; the index is built on the first query, not at startup."""
        from pagerless_copilot.ingest import iter_chunks
        from pagerless_copilot.retrieval.bm25 import Bm25Index

        index: Bm25Index | None = None

        def search(query: str, k: int) -> Sequence[ScoredChunk]:
            nonlocal index
            if index is None:
                index = Bm25Index.build(iter_chunks(corpus_dir))
            return index.search(query, k)

        return cls(search, "bm25")

    @classmethod
    def hybrid_rerank(cls, index_dir: Path) -> RunbookSearch:  # pragma: no cover - needs models
        from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder
        from pagerless_copilot.retrieval.pipeline import Retriever
        from pagerless_copilot.retrieval.rerank import CrossEncoderReranker
        from pagerless_copilot.retrieval.types import Mode

        retriever = Retriever.load(index_dir, SentenceTransformerEmbedder(), CrossEncoderReranker())
        return cls(
            lambda q, k: retriever.retrieve(q, Mode.HYBRID_RERANK, k=k).hits, "hybrid_rerank"
        )

    def search(self, query: str, k: int = 5) -> RunbookResult:
        hits = tuple(
            RunbookHit(
                citation=h.chunk.citation().render(),
                section_path=h.chunk.section_path,
                score=round(h.score, 4),
                text=h.chunk.text[:MAX_TEXT_CHARS],
            )
            for h in self._search(query, k)
        )
        self.log.append(
            (query, tuple(dict.fromkeys(h.citation.split("#")[0].strip("[") for h in hits)))
        )
        return RunbookResult(query=query, mode=self.mode, hits=hits)
