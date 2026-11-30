from __future__ import annotations

from pagerless_core import Completion
from pagerless_gateway.cache import SemanticCache, scope_key
from pagerless_gateway.testing import BagOfWordsEmbedder


def completion(text: str = "answer") -> Completion:
    return Completion(text=text, model="m", input_tokens=10, output_tokens=5, latency_ms=100)


class Clock:
    t = 0.0

    def __call__(self) -> float:
        return self.t


def test_exact_match_hits_without_embedding() -> None:
    emb = BagOfWordsEmbedder()
    cache = SemanticCache(emb, threshold=0.99)
    cache.put("s", "why is the pool exhausted", completion())
    hit = cache.get("s", "why is the pool exhausted")
    assert hit is not None and hit.kind == "exact" and hit.similarity == 1.0


def test_paraphrase_hits_and_unrelated_misses() -> None:
    cache = SemanticCache(BagOfWordsEmbedder(), threshold=0.8)
    cache.put("s", "how do I fix postgres connection pool exhaustion", completion("A"))
    near = cache.get("s", "how to fix postgres connection pool exhaustion?")
    assert near is not None and near.kind == "semantic" and near.completion.text == "A"
    assert cache.get("s", "what is the redis eviction policy") is None


def test_scope_isolates_models_system_prompts_and_temperature() -> None:
    assert scope_key("a", "sys", 0.0) != scope_key("b", "sys", 0.0)
    assert scope_key("a", "sys", 0.0) != scope_key("a", "other", 0.0)
    assert scope_key("a", "sys", 0.0) != scope_key("a", "sys", 0.7)
    cache = SemanticCache(BagOfWordsEmbedder())
    cache.put(scope_key("a", "", 0), "hello world", completion())
    assert cache.get(scope_key("b", "", 0), "hello world") is None


def test_entries_expire() -> None:
    clock = Clock()
    cache = SemanticCache(BagOfWordsEmbedder(), ttl_s=60, clock=clock)
    cache.put("s", "hello world", completion())
    clock.t = 61
    assert cache.get("s", "hello world") is None and len(cache) == 0


def test_oldest_entry_is_evicted_over_capacity() -> None:
    cache = SemanticCache(BagOfWordsEmbedder(), max_entries=2)
    for q in ("alpha one", "beta two", "gamma three"):
        cache.put("s", q, completion(q))
    assert len(cache) == 2
    assert cache.get("s", "alpha one") is None
    assert cache.get("s", "gamma three") is not None


def test_a_miss_then_put_embeds_the_text_once() -> None:
    class Counting(BagOfWordsEmbedder):
        calls = 0

        def embed_query(self, text: str):  # type: ignore[no-untyped-def]
            Counting.calls += 1
            return super().embed_query(text)

    cache = SemanticCache(Counting(), threshold=0.9)
    cache.put("s", "first question here", completion())
    Counting.calls = 0
    assert cache.get("s", "second question there") is None
    cache.put("s", "second question there", completion())
    assert Counting.calls == 1
