"""Heading-aware chunker: corpus documents -> `pagerless_core.Chunk`.

1. Split the body at Markdown headings (ignoring `#` inside code fences).
2. Merge runs of tiny sections (under `min_tokens`) so "## Impact\n\nNone." does
   not become a useless chunk on its own. The merged chunk keeps the first
   section's anchor; the later headings stay visible in its text.
3. Split sections over `max_tokens` on blank-line blocks, keeping fenced code
   whole, and repeat a short last block at the start of the next chunk.
4. Split a single block over `max_tokens` (a long log paste) by lines.

Every chunk's `text` starts with "<title> > <section path>" so a passage such as
"Restart the service" keeps its context when embedded or BM25-indexed alone.

Section anchors are lowercase slugs of the heading, unique within a document,
so citations render as `[doc-id#section]`. Token counts are approximate
(chars / 4): close enough to size chunks for a 512-token embedding model
without a tokenizer dependency.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from pagerless_core import Chunk

from .documents import CorpusDocument, load_documents
from .markdown import Section, slugify, split_sections

_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
INTRO_SECTION = "intro"
"""Anchor for text before a document's first heading."""


def approx_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


@dataclass(frozen=True, slots=True)
class ChunkConfig:
    max_tokens: int = 400
    min_tokens: int = 50
    overlap_tokens: int = 60


@dataclass(frozen=True, slots=True)
class _Piece:
    section: Section
    start: int
    end: int


def chunk_document(doc: CorpusDocument, cfg: ChunkConfig | None = None) -> list[Chunk]:
    cfg = cfg or ChunkConfig()
    body = doc.body
    sections = _merge_small(split_sections(body), body, cfg)
    anchors = _anchors(sections)

    chunks: list[Chunk] = []
    for sec in sections:
        pieces = (
            [_Piece(sec, sec.start, sec.end)]
            if approx_tokens(sec.text) <= cfg.max_tokens
            else _split_section(sec, body, cfg)
        )
        anchor = anchors[(sec.start, sec.end)]
        for part, piece in enumerate(pieces):
            passage = body[piece.start : piece.end].strip()
            if not passage:
                continue
            context = " > ".join((doc.title, *sec.heading_path))
            suffix = f"-{part + 1}" if len(pieces) > 1 else ""
            chunks.append(
                Chunk(
                    chunk_id=f"{doc.doc_id}#{anchor}{suffix}",
                    doc_id=doc.doc_id,
                    section=anchor,
                    section_path=(doc.title, *sec.heading_path),
                    text=f"{context}\n\n{passage}",
                )
            )
    return chunks


def iter_chunks(corpus_dir: Path, cfg: ChunkConfig | None = None) -> Iterator[Chunk]:
    """Yield every chunk of every document in a corpus directory, in a stable order."""
    for doc in load_documents(corpus_dir):
        yield from chunk_document(doc, cfg)


def _anchors(sections: list[Section]) -> dict[tuple[int, int], str]:
    seen: dict[str, int] = {}
    out: dict[tuple[int, int], str] = {}
    for sec in sections:
        base = slugify(sec.heading_path[-1], max_words=8) if sec.heading_path else ""
        base = base or INTRO_SECTION
        n = seen.get(base, 0) + 1
        seen[base] = n
        out[(sec.start, sec.end)] = base if n == 1 else f"{base}-{n}"
    return out


def _merge_small(sections: list[Section], body: str, cfg: ChunkConfig) -> list[Section]:
    out: list[Section] = []
    for sec in sections:
        if out:
            prev = out[-1]
            prev_small = approx_tokens(prev.text) < cfg.min_tokens
            fits = approx_tokens(body[prev.start : sec.end]) <= cfg.max_tokens
            if prev_small and fits:
                out[-1] = Section(
                    prev.heading_path, body[prev.start : sec.end], prev.start, sec.end
                )
                continue
        out.append(sec)
    # A tiny trailing section folds back into its predecessor when it fits.
    if len(out) >= 2 and approx_tokens(out[-1].text) < cfg.min_tokens:
        a, b = out[-2], out[-1]
        if approx_tokens(body[a.start : b.end]) <= cfg.max_tokens:
            out[-2:] = [Section(a.heading_path, body[a.start : b.end], a.start, b.end)]
    return out


def _blocks(sec: Section, body: str) -> list[tuple[int, int]]:
    """(start, end) offsets of blank-line-separated blocks; code fences stay whole."""
    blocks: list[tuple[int, int]] = []
    offset = sec.start
    block_start: int | None = None
    in_fence = False
    for line in body[sec.start : sec.end].split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        if line.strip() == "" and not in_fence:
            if block_start is not None:
                blocks.append((block_start, offset - 1))
                block_start = None
        elif block_start is None:
            block_start = offset
        offset += len(line) + 1
    if block_start is not None:
        blocks.append((block_start, min(offset - 1, sec.end)))
    return blocks


def _hard_split(start: int, end: int, body: str, max_tokens: int) -> list[tuple[int, int]]:
    """Split one oversized block by lines, and a single huge line by characters."""
    out: list[tuple[int, int]] = []
    max_chars = max_tokens * 4
    cur = start
    offset = start
    for line in body[start:end].split("\n"):
        line_end = offset + len(line)
        if line_end - cur > max_chars and offset > cur:
            out.append((cur, offset - 1))
            cur = offset
        while line_end - cur > max_chars:
            out.append((cur, cur + max_chars))
            cur += max_chars
        offset = line_end + 1
    if cur < end:
        out.append((cur, end))
    return out


def _split_section(sec: Section, body: str, cfg: ChunkConfig) -> list[_Piece]:
    units: list[tuple[int, int]] = []
    for s, e in _blocks(sec, body):
        if approx_tokens(body[s:e]) > cfg.max_tokens:
            units.extend(_hard_split(s, e, body, cfg.max_tokens))
        else:
            units.append((s, e))

    pieces: list[_Piece] = []
    cur: list[tuple[int, int]] = []
    for unit in units:
        if cur and approx_tokens(body[cur[0][0] : unit[1]]) > cfg.max_tokens:
            pieces.append(_Piece(sec, cur[0][0], cur[-1][1]))
            last = cur[-1]
            short = approx_tokens(body[last[0] : last[1]]) <= cfg.overlap_tokens
            fits = approx_tokens(body[last[0] : unit[1]]) <= cfg.max_tokens
            cur = [last] if short and fits else []
        cur.append(unit)
    if cur:
        pieces.append(_Piece(sec, cur[0][0], cur[-1][1]))
    return pieces
