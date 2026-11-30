"""Text embedders. The default is bge-small-en-v1.5 (384-d, ~33M params, CPU-friendly).

`sentence_transformers` is imported lazily so tests and CI never load torch or download
weights; they pass a fake `Embedder` instead.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import numpy as np
import numpy.typing as npt

DEFAULT_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
# bge v1.5 retrieval convention: instruction on the query side only.
BGE_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "

Vectors = npt.NDArray[np.float32]


@runtime_checkable
class Embedder(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed_documents(self, texts: Sequence[str]) -> Vectors:
        """Return L2-normalized vectors, shape (len(texts), dim)."""
        ...

    def embed_query(self, text: str) -> Vectors:
        """Return one L2-normalized vector, shape (dim,)."""
        ...


class SentenceTransformerEmbedder:
    def __init__(
        self,
        model_name: str = DEFAULT_EMBED_MODEL,
        *,
        query_instruction: str | None = None,
        batch_size: int = 32,
        device: str | None = None,
    ) -> None:
        from sentence_transformers import SentenceTransformer

        self._name = model_name
        self._model: Any = SentenceTransformer(model_name, device=device)
        if query_instruction is None:
            query_instruction = BGE_QUERY_INSTRUCTION if "bge" in model_name.lower() else ""
        self._query_instruction = query_instruction
        self._batch_size = batch_size
        dim = self._model.get_sentence_embedding_dimension()
        if dim is None:
            raise ValueError(f"{model_name} does not report an embedding dimension")
        self._dim = int(dim)

    @property
    def name(self) -> str:
        return self._name

    @property
    def dim(self) -> int:
        return self._dim

    def _encode(self, texts: Sequence[str]) -> Vectors:
        out = self._model.encode(
            list(texts),
            batch_size=self._batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return np.asarray(out, dtype=np.float32)

    def embed_documents(self, texts: Sequence[str]) -> Vectors:
        return self._encode(texts)

    def embed_query(self, text: str) -> Vectors:
        vec: Vectors = self._encode([self._query_instruction + text])[0]
        return vec
