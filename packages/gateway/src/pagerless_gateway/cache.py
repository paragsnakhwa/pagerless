"""Semantic cache: reuse an answer when a new prompt means the same as an earlier one.

Lookup order, cheapest first:
1. exact match on a hash of the prompt (free, no model)
2. embedding similarity: embed the prompt, take the closest earlier prompt in the same
   scope, and reuse its answer if cosine similarity >= ``threshold``

A *scope* is everything that must match exactly for an answer to be reusable: the logical
model, the system prompt and the temperature. Entries expire after ``ttl_s`` and the oldest
are evicted beyond ``max_entries``.

Known hazard: if the question and a long retrieved context share one message, two different
questions over the same context can look alike to the embedder. The threshold is therefore
set from a measured false-hit rate (see the README results), not by feel.
"""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import numpy as np
import numpy.typing as npt

from pagerless_core import Completion

Vector = npt.NDArray[np.float32]


class QueryEmbedder(Protocol):
    """The slice of Copilot's ``Embedder`` the cache needs; bge-small plugs in directly."""

    def embed_query(self, text: str) -> Vector: ...


def scope_key(model: str, system: str, temperature: float) -> str:
    return hashlib.sha256(f"{model}\x00{system}\x00{temperature}".encode()).hexdigest()[:16]


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class _Entry:
    scope: str
    text_hash: str
    vector: Vector
    completion: Completion
    expires_at: float


@dataclass(frozen=True)
class CacheHit:
    completion: Completion
    similarity: float
    kind: str  # "exact" or "semantic"


class SemanticCache:
    def __init__(
        self,
        embedder: QueryEmbedder,
        *,
        threshold: float = 0.92,
        ttl_s: float = 3600.0,
        max_entries: int = 2000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._embedder = embedder
        self.threshold = threshold
        self._ttl = ttl_s
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[int, _Entry] = OrderedDict()
        self._exact: dict[tuple[str, str], int] = {}
        self._next_id = 0
        self._vectors: OrderedDict[str, Vector] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def _embed(self, text: str) -> Vector:
        """Embed once per text: a miss is followed by ``put`` for the same text."""
        key = _text_hash(text)
        if key in self._vectors:
            return self._vectors[key]
        vector = self._embedder.embed_query(text)
        self._vectors[key] = vector
        if len(self._vectors) > 64:
            self._vectors.popitem(last=False)
        return vector

    def _evict_expired(self) -> None:
        now = self._clock()
        for eid in [i for i, e in self._entries.items() if e.expires_at <= now]:
            self._drop(eid)

    def _drop(self, eid: int) -> None:
        e = self._entries.pop(eid)
        self._exact.pop((e.scope, e.text_hash), None)

    def get(self, scope: str, text: str) -> CacheHit | None:
        """Blocking (the embedder runs on this thread); the Gateway calls it in a thread."""
        self._evict_expired()
        eid = self._exact.get((scope, _text_hash(text)))
        if eid is not None:
            return CacheHit(self._entries[eid].completion, 1.0, "exact")
        candidates = [(i, e) for i, e in self._entries.items() if e.scope == scope]
        if not candidates:
            return None
        query = self._embed(text)
        matrix = np.stack([e.vector for _, e in candidates])
        sims = matrix @ query
        best = int(np.argmax(sims))
        similarity = float(sims[best])
        if similarity < self.threshold:
            return None
        eid, entry = candidates[best]
        self._entries.move_to_end(eid)
        return CacheHit(entry.completion, similarity, "semantic")

    def put(self, scope: str, text: str, completion: Completion) -> None:
        self._evict_expired()
        key = (scope, _text_hash(text))
        if key in self._exact:
            return
        entry = _Entry(scope, key[1], self._embed(text), completion, self._clock() + self._ttl)
        eid = self._next_id
        self._next_id += 1
        self._entries[eid] = entry
        self._exact[key] = eid
        while len(self._entries) > self._max:
            self._drop(next(iter(self._entries)))
