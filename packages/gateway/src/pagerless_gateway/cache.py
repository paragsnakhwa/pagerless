"""Semantic cache: reuse an answer when a new prompt means the same as an earlier one.

Lookup order, cheapest first:
1. exact match on a hash of the prompt (free, no model)
2. embedding similarity: embed the prompt, take the closest earlier prompt in the same
   scope, and reuse its answer if cosine similarity >= ``threshold``

A *scope* is everything that must match exactly for an answer to be reusable: the logical
model, the system prompt and the temperature. Entries expire after ``ttl_s`` and the oldest
are evicted beyond ``max_entries``.

Two stores: ``SemanticCache`` keeps entries in the process (one replica); ``RedisSemanticCache``
keeps them in Redis so every replica shares one cache. Both embed in the Gateway process and
compare vectors with numpy: a scope holds at most a few thousand entries, so a brute-force scan
(about 1 ms for 2,000 x 384 floats) is simpler than a vector index and needs only plain Redis.

Known hazard: if the question and a long retrieved context share one message, two different
questions over the same context can look alike to the embedder. The threshold is therefore
set from a measured false-hit rate (see the README results), not by feel.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import numpy as np
import numpy.typing as npt

from pagerless_core import Completion

if TYPE_CHECKING:
    from redis import Redis

Vector = npt.NDArray[np.float32]


class QueryEmbedder(Protocol):
    """The slice of Copilot's ``Embedder`` the cache needs; bge-small plugs in directly."""

    def embed_query(self, text: str) -> Vector: ...


class Cache(Protocol):
    """What the Gateway needs from a cache. Blocking; the Gateway calls it in a thread."""

    def get(self, scope: str, text: str) -> CacheHit | None: ...

    def put(self, scope: str, text: str, completion: Completion) -> None: ...


def scope_key(model: str, system: str, temperature: float) -> str:
    return hashlib.sha256(f"{model}\x00{system}\x00{temperature}".encode()).hexdigest()[:16]


def _str(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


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


class _EmbedMemo:
    """Embed once per text: a miss is followed by ``put`` for the same text."""

    def __init__(self, embedder: QueryEmbedder, size: int = 64) -> None:
        self._embedder = embedder
        self._size = size
        self._vectors: OrderedDict[str, Vector] = OrderedDict()

    def __call__(self, text: str) -> Vector:
        key = _text_hash(text)
        if key in self._vectors:
            return self._vectors[key]
        vector = self._embedder.embed_query(text)
        self._vectors[key] = vector
        if len(self._vectors) > self._size:
            self._vectors.popitem(last=False)
        return vector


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
        self._embed = _EmbedMemo(embedder)
        self.threshold = threshold
        self._ttl = ttl_s
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[int, _Entry] = OrderedDict()
        self._exact: dict[tuple[str, str], int] = {}
        self._next_id = 0

    def __len__(self) -> int:
        return len(self._entries)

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


class RedisSemanticCache:
    """The same cache with entries in Redis, shared by every Gateway replica.

    Keys (``pgw:cache:`` prefix):
    - ``e:<scope>:<hash>``: hash with the vector bytes and the completion JSON; Redis expires it
      after ``ttl_s``. The id is derived from scope + prompt, so two replicas caching the same
      prompt write one entry, and an exact match is a single ``HGET``.
    - ``s:<scope>``: sorted set of entry ids in that scope, scored by expiry time.
    - ``all``: sorted set of every entry id, scored by insertion time, for the size cap.
    """

    def __init__(
        self,
        redis: Redis,
        embedder: QueryEmbedder,
        *,
        threshold: float = 0.92,
        ttl_s: float = 3600.0,
        max_entries: int = 2000,
        prefix: str = "pgw:cache:",
    ) -> None:
        self._r = redis
        self._embed = _EmbedMemo(embedder)
        self.threshold = threshold
        self._ttl = ttl_s
        self._max = max_entries
        self._p = prefix

    def _entry_key(self, eid: str) -> str:
        return f"{self._p}e:{eid}"

    def __len__(self) -> int:
        return int(self._r.zcard(self._p + "all"))

    def get(self, scope: str, text: str) -> CacheHit | None:
        eid = f"{scope}:{_text_hash(text)}"
        raw = self._r.hget(self._entry_key(eid), "c")
        if raw is not None:
            return CacheHit(Completion.model_validate_json(raw), 1.0, "exact")
        scope_set = f"{self._p}s:{scope}"
        self._r.zremrangebyscore(scope_set, "-inf", time.time())
        ids = [_str(i) for i in self._r.zrange(scope_set, 0, -1)]
        if not ids:
            return None
        pipe = self._r.pipeline(transaction=False)
        for i in ids:
            pipe.hget(self._entry_key(i), "v")
        blobs = pipe.execute()
        live = [(i, b) for i, b in zip(ids, blobs, strict=True) if b is not None]
        if not live:
            return None
        matrix = np.stack([np.frombuffer(b, dtype=np.float32) for _, b in live])
        sims = matrix @ self._embed(text)
        best = int(np.argmax(sims))
        if float(sims[best]) < self.threshold:
            return None
        raw = self._r.hget(self._entry_key(live[best][0]), "c")
        if raw is None:  # expired between the two reads
            return None
        return CacheHit(Completion.model_validate_json(raw), float(sims[best]), "semantic")

    def put(self, scope: str, text: str, completion: Completion) -> None:
        eid = f"{scope}:{_text_hash(text)}"
        vector = np.asarray(self._embed(text), dtype=np.float32)
        now = time.time()
        pipe = self._r.pipeline(transaction=True)
        pipe.hset(
            self._entry_key(eid),
            mapping={"v": vector.tobytes(), "c": json.dumps(completion.model_dump())},
        )
        pipe.expire(self._entry_key(eid), max(1, int(self._ttl)))
        pipe.zadd(f"{self._p}s:{scope}", {eid: now + self._ttl})
        pipe.zadd(self._p + "all", {eid: now}, nx=True)
        pipe.zremrangebyscore(self._p + "all", "-inf", now - self._ttl)  # expired entries
        pipe.execute()
        over = int(self._r.zcard(self._p + "all")) - self._max
        if over > 0:
            for item in self._r.zpopmin(self._p + "all", over):
                old_id = _str(item[0])
                old_scope = old_id.rsplit(":", 1)[0]
                self._r.delete(self._entry_key(old_id))
                self._r.zrem(f"{self._p}s:{old_scope}", old_id)
