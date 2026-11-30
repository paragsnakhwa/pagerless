"""Build corpus documents from pinned git repositories listed in `corpus/sources.toml`.

Every repository is pinned to a commit, so a rebuild produces byte-identical
files and the manifest hashes stay valid. See `corpus/README.md` for the format.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .documents import CorpusDocument
from .markdown import clean_markdown, first_h1, slugify, split_front_matter

_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{2})[-/](\d{2})(?!\d)")
# Words that say "this is a postmortem" without saying what broke.
_TOPIC_STOPWORDS = {
    "post",
    "mortem",
    "postmortem",
    "portmortem",
    "incident",
    "report",
    "update",
    "on",
    "the",
    "of",
    "and",
    "for",
    "a",
}
_MONTHS = {
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "sept",
    "oct",
    "nov",
    "dec",
    "january",
    "february",
    "march",
    "april",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
}
_ORDINAL_RE = re.compile(r"^\d+(st|nd|rd|th)$")
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")


@dataclass(frozen=True, slots=True)
class Repo:
    name: str
    url: str
    commit: str
    license: str
    attribution: str
    web_url: str
    """Template for a document's citation URL. Fields: {commit} {path} {fm_path}."""


@dataclass(frozen=True, slots=True)
class RunbookSpec:
    doc_id: str
    repo: str
    path: str
    title: str | None = None


@dataclass(frozen=True, slots=True)
class PostmortemSpec:
    repo: str
    org: str
    paths: tuple[str, ...] = ()
    glob: str | None = None
    exclude: tuple[str, ...] = ()
    ids: dict[str, str] = field(default_factory=dict)
    """Hand-picked doc ids by path, for files whose name and title make a poor topic."""


@dataclass(frozen=True, slots=True)
class SourcesConfig:
    repos: dict[str, Repo]
    runbooks: tuple[RunbookSpec, ...]
    postmortems: tuple[PostmortemSpec, ...] = field(default_factory=tuple)


def load_sources(path: Path) -> SourcesConfig:
    raw: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    repos = {name: Repo(name=name, **cfg) for name, cfg in raw.get("repos", {}).items()}
    runbooks = tuple(
        RunbookSpec(doc_id=r["id"], repo=r["repo"], path=r["path"], title=r.get("title"))
        for r in raw.get("runbooks", [])
    )
    postmortems = tuple(
        PostmortemSpec(
            repo=p["repo"],
            org=p["org"],
            paths=tuple(p.get("paths", ())),
            glob=p.get("glob"),
            exclude=tuple(p.get("exclude", ())),
            ids=dict(p.get("ids", {})),
        )
        for p in raw.get("postmortems", [])
    )
    for repo_name in [r.repo for r in runbooks] + [p.repo for p in postmortems]:
        if repo_name not in repos:
            raise ValueError(f"unknown repo {repo_name!r} in sources")
    return SourcesConfig(repos=repos, runbooks=runbooks, postmortems=postmortems)


def checkout(repo: Repo, cache_dir: Path, sparse_paths: list[str]) -> Path:
    """Shallow, sparse checkout of `repo` at its pinned commit. Reuses the cache when it matches."""
    dest = cache_dir / repo.name
    head = dest / ".git" / "HEAD"
    if head.exists() and _git(dest, "rev-parse", "HEAD").strip() == repo.commit:
        _git(dest, "sparse-checkout", "set", "--no-cone", *sparse_paths)
        return dest
    dest.mkdir(parents=True, exist_ok=True)
    if not head.exists():
        _git(dest, "init", "-q")
        _git(dest, "remote", "add", "origin", repo.url)
    _git(dest, "sparse-checkout", "set", "--no-cone", *sparse_paths)
    _git(dest, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", repo.commit)
    _git(dest, "checkout", "-q", "--force", "FETCH_HEAD")
    return dest


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def runbook_document(spec: RunbookSpec, repo: Repo, raw_text: str) -> CorpusDocument:
    meta, body = split_front_matter(raw_text)
    title = spec.title or _str(meta.get("title")) or first_h1(body)
    if not title:
        raise ValueError(f"{spec.path}: no title in front matter or first heading")
    # Drop a leading H1 even when it differs from the title (e.g. "# KubePodCrashLooping").
    body = clean_markdown(body, title=None)
    return CorpusDocument(
        doc_id=spec.doc_id,
        title=title,
        body=body,
        source_url=_web_url(repo, spec.path, meta),
        license=repo.license,
        attribution=repo.attribution,
        source_repo=repo.url,
        source_path=spec.path,
        source_version=repo.commit,
    )


def postmortem_document(
    spec: PostmortemSpec, repo: Repo, path: str, raw_text: str, taken: set[str]
) -> CorpusDocument:
    meta, body = split_front_matter(raw_text)
    title = _str(meta.get("title")) or first_h1(body) or Path(path).stem
    date = _find_date(_str(meta.get("date")), _str(meta.get("path")), path)
    if date is None:
        raise ValueError(f"{path}: cannot find a publication or incident date")
    yyyy, mm, dd = date
    doc_id = spec.ids.get(path) or postmortem_doc_id(
        spec.org, Path(path).stem, title, yyyy, mm, taken
    )
    if doc_id in taken:
        raise ValueError(f"{path}: doc id {doc_id!r} is already used")
    if not doc_id.endswith(f"-{yyyy}-{mm}"):
        raise ValueError(f"{path}: doc id {doc_id!r} must end with the incident month {yyyy}-{mm}")
    taken.add(doc_id)
    return CorpusDocument(
        doc_id=doc_id,
        title=title,
        body=clean_markdown(body, title=None),
        source_url=_web_url(repo, path, meta),
        license=repo.license,
        attribution=repo.attribution,
        source_repo=repo.url,
        source_path=path,
        source_version=repo.commit,
        published=f"{yyyy}-{mm}-{dd}",
    )


def postmortem_doc_id(org: str, stem: str, title: str, yyyy: str, mm: str, taken: set[str]) -> str:
    """`pm-<org>-<topic>-<yyyy>-<mm>`; the topic keeps ids unique within a month.

    The topic comes from the file name with its date and words like
    "postmortem" removed, falling back to the title. A clash gets "-2", "-3".
    """
    topic = _topic(_DATE_RE.sub("", stem), org) or _topic(title, org) or "incident"
    base = f"pm-{slugify(org)}-{topic}"
    doc_id, n = f"{base}-{yyyy}-{mm}", 2
    while doc_id in taken:
        doc_id, n = f"{base}-{n}-{yyyy}-{mm}", n + 1
    return doc_id


def _topic(text: str, org: str) -> str:
    """Up to 5 words that say what broke: drops filler, the org's own name and dates."""
    drop = _TOPIC_STOPWORDS | _MONTHS | set(slugify(org).split("-")) | {"org"}
    # Ordinals ("25th") and years are dates; versions ("1-24-0") and codes ("504") stay.
    words = [
        w
        for w in slugify(text).split("-")
        if w and w not in drop and not _ORDINAL_RE.match(w) and not _YEAR_RE.match(w)
    ]
    return "-".join(words[:5])


def _find_date(*candidates: str | None) -> tuple[str, str, str] | None:
    for c in candidates:
        if c and (m := _DATE_RE.search(c)):
            return m.group(1), m.group(2), m.group(3)
    return None


def _str(v: object) -> str | None:
    return str(v) if v is not None else None


def _web_url(repo: Repo, path: str, meta: dict[str, Any]) -> str:
    return repo.web_url.format(commit=repo.commit, path=path, fm_path=meta.get("path", ""))


def build_from_git(config: SourcesConfig, cache_dir: Path) -> Iterator[CorpusDocument]:
    """Check out every pinned repo and yield its normalized documents."""
    taken: set[str] = set()
    for name, repo in config.repos.items():
        runbooks = [r for r in config.runbooks if r.repo == name]
        postmortems = [p for p in config.postmortems if p.repo == name]
        sparse = [r.path for r in runbooks]
        for p in postmortems:
            sparse.extend(p.paths)
            if p.glob:
                sparse.append(p.glob)
        if not sparse:
            continue
        root = checkout(repo, cache_dir, sparse)
        for r in runbooks:
            yield runbook_document(r, repo, (root / r.path).read_text(encoding="utf-8"))
        for p in postmortems:
            for path in _expand(root, p):
                text = (root / path).read_text(encoding="utf-8")
                yield postmortem_document(p, repo, path, text, taken)


def _expand(root: Path, spec: PostmortemSpec) -> list[str]:
    paths = list(spec.paths)
    if spec.glob:
        paths.extend(str(p.relative_to(root)) for p in sorted(root.glob(spec.glob)))
    return [p for p in paths if not any(Path(p).match(x) for x in spec.exclude)]
