"""Copilot CLI: build the index, search it, and run the dev retrieval eval.

uv run python -m pagerless_copilot build-index
uv run python -m pagerless_copilot search "etcd lost quorum" --mode hybrid_rerank
uv run python -m pagerless_copilot eval
uv run python -m pagerless_copilot ask "etcd lost quorum, what now?"
uv run python -m pagerless_copilot serve        # web page on http://localhost:8100

Set OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 to send each command's trace to the
Compose collector (Phoenix for traces, Grafana for metrics).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from pagerless_copilot.answer import StubAnswerClient, answer_question
from pagerless_copilot.evaluate import abstention_at, evaluate, load_queries, markdown_table
from pagerless_copilot.ingest import iter_chunks
from pagerless_copilot.retrieval.embed import DEFAULT_EMBED_MODEL, SentenceTransformerEmbedder
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.rerank import DEFAULT_RERANK_MODEL, CrossEncoderReranker
from pagerless_copilot.retrieval.types import Mode
from pagerless_core import ModelClient
from pagerless_core.routing import default_client
from pagerless_core.tracing import (
    TracedModelClient,
    set_attributes,
    setup_telemetry,
    shutdown_telemetry,
    span,
)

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


def _answer_client() -> ModelClient:
    client = default_client()  # the Gateway, else Gemini or Anthropic by whichever key is set
    if client is not None:
        return client
    print("No model key: stub model (no model call, no cost).", file=sys.stderr)
    return StubAnswerClient()


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    from pagerless_copilot.web import create_app

    mode = Mode(args.mode)
    if mode is Mode.BM25:  # no models: what the Kubernetes deployment runs
        retriever = Retriever.bm25_only(iter_chunks(args.corpus))
    else:
        retriever = _load(args, with_reranker=True)
    retriever.retrieve("warm up", mode)  # load weights before the first question
    app = create_app(retriever, _answer_client(), mode)
    uvicorn.run(app, host=args.host, port=args.port)


def cmd_ask(args: argparse.Namespace) -> None:
    retriever = _load(args, with_reranker=True)
    client = _answer_client()
    with span("copilot.ask", attrs={"input.value": args.question}) as root:
        result = retriever.retrieve(args.question, Mode.HYBRID_RERANK)
        trace = answer_question(args.question, result, TracedModelClient(client))
        set_attributes(root, {"output.value": trace.answer.answer})
        trace_id = root.get_span_context().trace_id
    print(trace.answer.answer)
    if trace.abstain_reason:
        print(f"(abstained: {trace.abstain_reason})")
    if trace_id:
        print(f"trace id: {trace_id:032x}")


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

    a = sub.add_parser("ask", help="retrieve, answer with citations, print the trace id")
    a.add_argument("question")
    a.set_defaults(fn=cmd_ask)

    w = sub.add_parser("serve", help="web page: ask a question, see the cited answer")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8100)
    w.add_argument(
        "--mode",
        choices=[Mode.BM25.value, Mode.HYBRID_RERANK.value],
        default=Mode.HYBRID_RERANK.value,
        help="bm25 needs no models or index (builds from --corpus at startup)",
    )
    w.add_argument(
        "--corpus",
        type=Path,
        default=Path(os.environ.get("PAGERLESS_CORPUS_DIR") or DEFAULT_CORPUS),
    )
    w.set_defaults(fn=cmd_serve)

    args = p.parse_args(argv)
    setup_telemetry("copilot")
    try:
        args.fn(args)
    finally:
        shutdown_telemetry()


if __name__ == "__main__":
    main()
