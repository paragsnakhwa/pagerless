"""Markdown helpers: front matter, cleanup, and heading-aware sectioning."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from typing import Any

import yaml

_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# Hugo `{{< x >}}` / `{{% x %}}` and Zola `{{ x() }}` / `{% x %}` shortcodes.
_SHORTCODE_RE = re.compile(
    r"\{\{[<%].*?[%>]\}\}|\{\{\s*\w+\(.*?\)\s*\}\}|\{%\s*\w+.*?%\}", re.DOTALL
)
_BLANK_RUN_RE = re.compile(r"\n{3,}")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_words: int | None = None) -> str:
    """Lowercase ASCII slug, e.g. "Check `pg_stat_activity`!" -> "check-pg-stat-activity"."""
    words = [w for w in _SLUG_STRIP_RE.split(text.lower()) if w]
    if max_words is not None:
        words = words[:max_words]
    return "-".join(words)


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Split YAML (`---`) or TOML (`+++`) front matter from a Markdown body.

    Malformed front matter is treated as absent rather than failing the run.
    """
    for fence, loader in (("---", _load_yaml), ("+++", tomllib.loads)):
        if text.startswith(fence + "\n") or text.startswith(fence + "\r\n"):
            end = text.find("\n" + fence, len(fence))
            if end == -1:
                return {}, text
            raw = text[len(fence) + 1 : end]
            rest = text[end + len(fence) + 1 :].lstrip("\r\n")
            try:
                meta = loader(raw)
            except (yaml.YAMLError, tomllib.TOMLDecodeError):
                return {}, rest
            return (meta if isinstance(meta, dict) else {}), rest
    return {}, text


def _load_yaml(raw: str) -> Any:
    return yaml.safe_load(raw)


def clean_markdown(body: str, title: str | None = None) -> str:
    """Remove noise that hurts retrieval but keep structure and code blocks.

    - HTML comments, static-site shortcodes and images are dropped (image alt text stays).
    - A leading H1 that repeats the title is dropped (the title is stored separately).
    - Runs of blank lines collapse to one blank line.
    """
    body = _HTML_COMMENT_RE.sub("", body)
    body = _SHORTCODE_RE.sub("", body)
    body = _MD_IMAGE_RE.sub(lambda m: m.group(1), body)
    body = _HTML_IMG_RE.sub("", body)
    body = body.replace("\r\n", "\n")
    lines = body.strip("\n").split("\n")
    if lines:
        m = _HEADING_RE.match(lines[0])
        if m and len(m.group(1)) == 1 and (title is None or _norm(m.group(2)) == _norm(title)):
            lines = lines[1:]
    out = "\n".join(line.rstrip() for line in lines).strip("\n")
    return _BLANK_RUN_RE.sub("\n\n", out)


def first_h1(body: str) -> str | None:
    for line in body.split("\n"):
        m = _HEADING_RE.match(line)
        if m and len(m.group(1)) == 1:
            return m.group(2).strip()
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


@dataclass(frozen=True, slots=True)
class Section:
    heading_path: tuple[str, ...]  # e.g. ("Diagnosis", "Check disk usage")
    text: str  # section text including its own heading line
    start: int  # char offset into the body
    end: int


def split_sections(body: str) -> list[Section]:
    """Split Markdown into sections at ATX headings, ignoring `#` inside code fences.

    Text before the first heading becomes a section with an empty heading path.
    """
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    in_fence = False
    offset = 0
    cur_start = 0
    cur_path: tuple[str, ...] = ()

    def close(end: int) -> None:
        text = body[cur_start:end].strip("\n")
        if text.strip():
            # Recompute exact offsets after stripping newlines.
            lead = len(body[cur_start:end]) - len(body[cur_start:end].lstrip("\n"))
            start = cur_start + lead
            sections.append(Section(cur_path, text, start, start + len(text)))

    for line in body.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            m = _HEADING_RE.match(line)
            if m:
                close(offset)
                level, heading = len(m.group(1)), m.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, heading))
                cur_path = tuple(h for _, h in stack)
                cur_start = offset
        offset += len(line) + 1
    close(len(body))
    return sections


def wikitext_headings_to_markdown(text: str) -> str:
    """Convert MediaWiki `== Heading ==` lines (as returned by TextExtracts) to ATX headings.

    `== X ==` maps to `## X`, matching the level the wiki renders it at; the page
    title plays the role of `#`.
    """

    def repl(m: re.Match[str]) -> str:
        return "#" * len(m.group(1)) + " " + m.group(2).strip()

    return re.sub(r"^(={2,6})\s*(.+?)\s*\1\s*$", repl, text, flags=re.MULTILINE)
