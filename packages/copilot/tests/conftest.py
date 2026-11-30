"""Fakes so retrieval tests never load torch or download weights."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

import numpy as np
import pytest

from pagerless_copilot.retrieval.embed import Vectors
from pagerless_core import ChatMessage, Chunk, Completion

_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


class HashingEmbedder:
    """Deterministic bag-of-words embedder: good enough to rank keyword matches."""

    def __init__(self, dim: int = 64, name: str = "fake/hashing-64") -> None:
        self._dim = dim
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def dim(self) -> int:
        return self._dim

    def _one(self, text: str) -> Vectors:
        v = np.zeros(self._dim, dtype=np.float32)
        for t in _tokens(text):
            v[int(hashlib.md5(t.encode()).hexdigest(), 16) % self._dim] += 1.0
        n = float(np.linalg.norm(v))
        return v / n if n else v

    def embed_documents(self, texts: Sequence[str]) -> Vectors:
        return np.stack([self._one(t) for t in texts])

    def embed_query(self, text: str) -> Vectors:
        return self._one(text)


class OverlapReranker:
    """Scores a passage by how many distinct query words it contains."""

    name = "fake/overlap"

    def score(self, query: str, passages: Sequence[str]) -> list[float]:
        q = set(_tokens(query))
        return [float(len(q & set(_tokens(p)))) for p in passages]


class ScriptedClient:
    """ModelClient that returns a fixed reply and records what it was sent."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[list[ChatMessage]] = []

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        self.calls.append(messages)
        return Completion(
            text=self.reply,
            model=f"scripted/{model}",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1.0,
        )


def _chunk(doc_id: str, section: str, title: str, body: str) -> Chunk:
    return Chunk(
        chunk_id=f"{doc_id}#{section}",
        doc_id=doc_id,
        section=section,
        section_path=(title, section),
        text=f"{title} > {section}\n\n{body}",
    )


FIXTURE_CHUNKS = (
    _chunk(
        "runbook-etcd-insufficient-members",
        "meaning",
        "etcdInsufficientMembers",
        "Fires when etcd has too few members for quorum; the Kubernetes API turns read only.",
    ),
    _chunk(
        "runbook-etcd-insufficient-members",
        "mitigation",
        "etcdInsufficientMembers",
        "Restore failed etcd members or restore the cluster from a snapshot backup.",
    ),
    _chunk(
        "runbook-postgres-xid-wraparound",
        "risk",
        "pg_xid_wraparound",
        "Transaction id wraparound will force postgres to shut down; vacuum old tables.",
    ),
    _chunk(
        "runbook-kubernetes-pod-crashlooping",
        "diagnosis",
        "Kube Pod Crash Looping",
        "Check pod logs and events with kubectl describe to see why containers restart.",
    ),
    _chunk(
        "runbook-redis-sre-survival-guide",
        "failover",
        "Redis survival guide",
        "Slow commands block redis so sentinel marks it down and starts a failover.",
    ),
    _chunk(
        "pm-rust-docsrs-outage-2019-10",
        "intro",
        "docs.rs outage postmortem",
        "The website went down because no disk space was left on the server.",
    ),
)


@pytest.fixture
def chunks() -> tuple[Chunk, ...]:
    return FIXTURE_CHUNKS


@pytest.fixture
def embedder() -> HashingEmbedder:
    return HashingEmbedder()


@pytest.fixture
def reranker() -> OverlapReranker:
    return OverlapReranker()


@pytest.fixture
def scripted_client() -> type[ScriptedClient]:
    return ScriptedClient
