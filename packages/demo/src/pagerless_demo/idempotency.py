"""Idempotency keys for the demo's mutating ``/admin`` endpoints.

A client sends ``Idempotency-Key: <key>`` with a mutation. The first request with a key
applies the change and stores the response; any later request with the same key gets the
stored response back (``Idempotent-Replayed: true``) and changes nothing. That is what lets
a worker that crashed after sending a request, but before saving the answer, send it again.

- Same key, different body: 422. A key names one request, not a slot to reuse.
- Same key while the first request is still running: 409, which the client retries.
- A failure before the change is applied forgets the key, so a retry applies it.

Keys live in memory for ``ttl_s``. A real service keeps them in its database, in the same
transaction as the change; the demo's state is in memory anyway, so a restart loses both.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

JSON = dict[str, Any]


class KeyReusedError(Exception):
    """The key was used before with a different request."""


class KeyInFlightError(Exception):
    """The first request with this key hasn't finished."""


@dataclass
class _Entry:
    fingerprint: str
    created: float
    done: bool = False
    status: int = 0
    body: JSON | None = None


def fingerprint(method: str, path: str, body: JSON | None) -> str:
    raw = json.dumps([method, path, body or {}], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class IdempotencyStore:
    def __init__(self, ttl_s: float = 24 * 3600, max_keys: int = 50_000) -> None:
        self._ttl_s = ttl_s
        self._max = max_keys
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def _expire(self, now: float) -> None:
        while self._entries:
            key, entry = next(iter(self._entries.items()))
            if now - entry.created < self._ttl_s and len(self._entries) <= self._max:
                break
            del self._entries[key]

    async def run(
        self,
        key: str | None,
        fp: str,
        apply: Callable[[], Awaitable[tuple[int, JSON]]],
    ) -> tuple[int, JSON, bool]:
        """Apply once per key. Returns (status, body, replayed).

        ``apply`` runs at most once per key unless it raises, in which case the key is
        forgotten (nothing was stored, so nothing is replayed). Without a key, ``apply``
        runs every time: that is the unsafe path the chaos test compares against.
        """
        if key is None:
            status, body = await apply()
            return status, body, False
        now = time.time()
        self._expire(now)
        entry = self._entries.get(key)
        if entry is not None:
            if entry.fingerprint != fp:
                raise KeyReusedError(key)
            if not entry.done:
                raise KeyInFlightError(key)
            assert entry.body is not None
            return entry.status, entry.body, True
        # The check above and this insert run without an await between them, so two
        # requests with one key can't both get here (one event loop, one process).
        entry = _Entry(fingerprint=fp, created=now)
        self._entries[key] = entry
        try:
            status, body = await apply()
        except BaseException:
            del self._entries[key]
            raise
        entry.done, entry.status, entry.body = True, status, body
        return status, body, False
