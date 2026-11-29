"""`uv run python -m pagerless_copilot.ingest <command>`

Commands:
  build             check out pinned git sources and (re)write their documents
  fetch-wikimedia   add Wikimedia incident reports (needs wikitech.wikimedia.org)
  manifest          rewrite manifest.txt from the files on disk
  verify            check files against manifest.txt and that every doc chunks
  stats             document and chunk counts per source
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter
from pathlib import Path

from .chunker import ChunkConfig, chunk_document
from .documents import load_documents, write_document
from .manifest import verify_manifest, write_manifest
from .sources import build_from_git, load_sources
from .wikimedia import fetch_incidents


def _default_corpus() -> Path:
    here = Path.cwd()
    for d in (here, *here.parents):
        if (d / "corpus" / "sources.toml").exists():
            return d / "corpus"
    return here / "corpus"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pagerless_copilot.ingest",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--corpus", type=Path, default=None, help="corpus directory")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument(
        "--cache-dir", type=Path, default=Path.home() / ".cache" / "pagerless" / "sources"
    )
    w = sub.add_parser("fetch-wikimedia")
    w.add_argument("--since-year", type=int, default=2019)
    w.add_argument("--limit", type=int, default=100)
    w.add_argument("--min-chars", type=int, default=1500)
    sub.add_parser("manifest")
    sub.add_parser("verify")
    sub.add_parser("stats")
    args = parser.parse_args(argv)
    corpus: Path = args.corpus or _default_corpus()

    if args.cmd == "build":
        config = load_sources(corpus / "sources.toml")
        n = 0
        for doc in build_from_git(config, args.cache_dir):
            write_document(corpus, doc)
            n += 1
        write_manifest(corpus)
        print(f"wrote {n} documents from git sources; manifest updated")
    elif args.cmd == "fetch-wikimedia":
        taken = {d.doc_id for d in load_documents(corpus)}
        n = 0
        for doc in fetch_incidents(
            since_year=args.since_year, limit=args.limit, min_chars=args.min_chars, taken=taken
        ):
            write_document(corpus, doc)
            n += 1
            print(f"  {doc.doc_id}", file=sys.stderr)
        write_manifest(corpus)
        print(f"wrote {n} Wikimedia incident reports; manifest updated")
    elif args.cmd == "manifest":
        print(f"{len(write_manifest(corpus))} entries written")
    elif args.cmd == "verify":
        problems = verify_manifest(corpus)
        for doc in load_documents(corpus):
            if not chunk_document(doc):
                problems.append(f"no chunks: {doc.doc_id}")
        for p in problems:
            print(p, file=sys.stderr)
        print("ok" if not problems else f"{len(problems)} problems")
        return 1 if problems else 0
    elif args.cmd == "stats":
        print(render_stats(corpus))
    return 0


def render_stats(corpus: Path, cfg: ChunkConfig | None = None) -> str:
    docs = Counter[str]()
    chunks = Counter[str]()
    sizes: list[int] = []
    licenses = Counter[str]()
    for doc in load_documents(corpus):
        parts = doc.source_repo.rstrip("/").removesuffix(".git").split("/")
        origin = (
            "wikitech.wikimedia.org" if "wikimedia" in doc.source_repo else "/".join(parts[-2:])
        )
        key = f"{doc.doc_type}: {origin}"
        docs[key] += 1
        licenses[doc.license] += 1
        cs = chunk_document(doc, cfg)
        chunks[key] += len(cs)
        sizes.extend(len(c.text) // 4 for c in cs)
    lines = ["| Source | Docs | Chunks |", "|---|---:|---:|"]
    lines += [f"| {k} | {docs[k]} | {chunks[k]} |" for k in sorted(docs)]
    lines.append(f"| **Total** | **{sum(docs.values())}** | **{sum(chunks.values())}** |")
    if sizes:
        q = statistics.quantiles(sizes, n=20)
        lines.append("")
        lines.append(
            f"Chunk size (approx tokens): median {statistics.median(sizes):.0f}, "
            f"p5 {q[0]:.0f}, p95 {q[-1]:.0f}, max {max(sizes)}"
        )
    lines.append("Licenses: " + ", ".join(f"{k} ({v})" for k, v in sorted(licenses.items())))
    return "\n".join(lines)
