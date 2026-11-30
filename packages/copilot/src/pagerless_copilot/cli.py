"""Copilot CLI: build the index, search it, and run the dev retrieval eval.

uv run python -m pagerless_copilot build-index
uv run python -m pagerless_copilot search "etcd lost quorum" --mode hybrid_rerank
uv run python -m pagerless_copilot eval
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from pagerless_copilot.evaluate import abstention_at, evaluate, load_queries, markdown_table
from pagerless_copilot.ingest import iter_chunks
from pagerless_copilot.retrieval.embed import DEFAULT_EMBED_MODEL, SentenceTransformerEmbedder
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.rerank import DEFAULT_RERANK_MODEL, CrossEncoderReranker
from pagerless_copilot.retrieval.types import Mode

REPO = Path(__file__).resolve().parents[4]
DEFAULT_CORPUS = REPO / "corpus"
DEFAULT_INDEX = REPO / ".cache" / "copilot-index"
DEFAULT_QUERIES = REPO / "packages" / "copilot" / "eval" / "dev_queries.jsonl"


def _load(args: argparse.Namespace, with_reranker: bool) -> Retriever:
    embedder = SentenceTransformerEmbedder(args.embed_model)
    reranker = CrossEncoderReranker(args.rerank_model) if with_reranker else None
    return Retriever.load(args.index, embedder, reranker)


def cmd_build(args: argparse.Namespace) -> None:
    chunks = list(iter_chunks(args.corpus))
    t0 = time.perf_counter()
    Retriever.build(chunks, SentenceTransformerEmbedder(args.embed_model), args.index)
    print(f"indexed {len(chunks)} chunks into {args.index} in {time.perf_counter() - t0:.1f}s")


def cmd_search(args: argparse.Namespace) -> None:
    mode = Mode(args.mode)
    retriever = _load(args, with_reranker=mode is Mode.HYBRID_RERANK)
    result = retriever.retrieve(args.query, mode, k=args.k)
    for i, h in enumerate(result.hits, start=1):
        print(f"{i}. {h.score:8.3f}  {h.chunk.citation().render()}")
    print(json.dumps({k: round(v, 1) for k, v in result.timings_ms.items()}))


def cmd_eval(args: argparse.Namespace) -> None:
    retriever = _load(args, with_reranker=True)
    queries = load_queries(args.queries)
    retriever.retrieve("warm up", Mode.HYBRID_RERANK)  # load weights before timing
    reports = [evaluate(retriever, queries, m) for m in Mode]
    print(markdown_table(reports))
    rr = reports[-1]
    print("\nAbstention on the reranker's top score (unanswerable caught / answerable lost):")
    for t in (-6.0, -4.0, -2.0, 0.0, 2.0):
        caught, lost = abstention_at(rr, t)
        print(f"  threshold {t:+.1f}: {caught:.2f} / {lost:.2f}")
    for r in reports:
        print(f"misses {r.mode.value}: {', '.join(r.misses) or '-'}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="pagerless_copilot")
    p.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    p.add_argument("--embed-model", default=DEFAULT_EMBED_MODEL)
    p.add_argument("--rerank-model", default=DEFAULT_RERANK_MODEL)
    sub = p.add_subparsers(required=True)

    b = sub.add_parser("build-index")
    b.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    b.set_defaults(fn=cmd_build)

    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--mode", choices=[m.value for m in Mode], default=Mode.HYBRID_RERANK.value)
    s.add_argument("-k", type=int, default=5)
    s.set_defaults(fn=cmd_search)

    e = sub.add_parser("eval")
    e.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    e.set_defaults(fn=cmd_eval)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
