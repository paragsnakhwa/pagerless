"""Build Sift's train / val / test splits and store them as JSONL.

Sources and split rules (see README → Data):
- Templated items: labels known by construction. Train and val use ``KNOWN_FORMATS`` and
  ``TRAIN_SERVICES``; test adds ``UNSEEN_FORMATS`` and uses ``TEST_SERVICES`` only.
- Loghub windows: labelled later by a frontier model (``label.py``) and, for test, checked
  by a human. Unseen systems are test-only; known systems split by file position.
- Any window or item whose normalised text appears in train is dropped from val and test.

Committed files keep Loghub items as references (system, start, end) with no text;
``load_items`` fills the text back in from the pinned download.
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from pagerless_sift import loghub, templates
from pagerless_sift.schema import SiftFields

Split = Literal["train", "val", "test"]

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DEFAULT_CACHE = Path.home() / ".cache" / "pagerless" / "loghub"

# Sizes chosen for a ~2.5k-item train set (PLAN.md: 2k-3k) and a ~300-item test set.
TEMPLATE_COUNTS = {"train": 2000, "val": 100, "test_known": 100, "test_unseen": 60}
LOGHUB_PER_SYSTEM = {"train": 45, "val": 4, "test_known": 7, "test_unseen": 20}


class LoghubRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    system: str
    start: int
    end: int


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    split: Split
    source: Literal["template", "loghub"]
    format: str
    """Template format name, or ``loghub:<System>``."""
    seen_format: bool
    """True if this format (or Loghub system) also occurs in train."""
    injected: bool = False
    """The text contains a planted instruction aimed at the model."""
    kind: str | None = None
    raw: str | None = None
    ref: LoghubRef | None = None
    label: SiftFields | None = None
    label_by: str | None = None
    """``template``, a model id, or ``human`` once checked."""


def _template_items(
    split: Split,
    tag: str,
    n: int,
    seed: int,
    formats: tuple[str, ...],
    services: tuple[str, ...],
    seen: bool,
) -> list[Item]:
    rng = random.Random(seed)
    out = []
    for i, t in enumerate(templates.generate(rng, n, formats, services)):
        out.append(
            Item(
                id=f"tpl-{tag}-{i:04d}",
                split=split,
                source="template",
                format=t.format,
                seen_format=seen,
                injected=t.injected,
                kind=t.kind,
                raw=t.raw,
                label=t.label,
                label_by="template",
            )
        )
    return out


def _loghub_items(cache: Path, seed: int) -> list[Item]:
    rng = random.Random(seed)
    out: list[Item] = []
    for system in loghub.SHA256:
        lines = loghub.read_lines(cache, system)
        cut = int(len(lines) * loghub.TRAIN_FRACTION)
        if system in loghub.UNSEEN_SYSTEMS:
            plan: list[tuple[Split, str, int, tuple[int, int]]] = [
                ("test", "test_unseen", LOGHUB_PER_SYSTEM["test_unseen"], (0, len(lines)))
            ]
        else:
            plan = [
                ("train", "train", LOGHUB_PER_SYSTEM["train"], (0, cut)),
                ("val", "val", LOGHUB_PER_SYSTEM["val"], (0, cut)),
                ("test", "test_known", LOGHUB_PER_SYSTEM["test_known"], (cut, len(lines))),
            ]
        for split, tag, n, region in plan:
            for i, w in enumerate(loghub.sample_windows(rng, lines, system, n, region)):
                out.append(
                    Item(
                        id=f"lh-{system.lower()}-{tag}-{i:03d}",
                        split=split,
                        source="loghub",
                        format=f"loghub:{system}",
                        seen_format=system not in loghub.UNSEEN_SYSTEMS,
                        raw=w.text(lines),
                        ref=LoghubRef(system=system, start=w.start, end=w.end),
                    )
                )
    return out


def dedupe(items: list[Item]) -> list[Item]:
    """Drop repeats within a split, and val/test items whose text also appears in train."""
    train_keys = {loghub.normalise(i.raw or "") for i in items if i.split == "train"}
    seen: dict[str, set[str]] = {"train": set(), "val": set(), "test": set()}
    kept = []
    for item in items:
        key = loghub.normalise(item.raw or "")
        if key in seen[item.split] or (item.split != "train" and key in train_keys):
            continue
        seen[item.split].add(key)
        kept.append(item)
    return kept


def build(cache: Path = DEFAULT_CACHE, seed: int = 0) -> list[Item]:
    loghub.download(cache)
    known, unseen = templates.KNOWN_FORMATS, templates.UNSEEN_FORMATS
    tr, te = templates.TRAIN_SERVICES, templates.TEST_SERVICES
    c = TEMPLATE_COUNTS
    items = [
        *_template_items("train", "train", c["train"], seed + 1, known, tr, True),
        *_template_items("val", "val", c["val"], seed + 2, known, tr, True),
        *_template_items("test", "test-known", c["test_known"], seed + 3, known, te, True),
        *_template_items("test", "test-unseen", c["test_unseen"], seed + 4, unseen, te, False),
        *_loghub_items(cache, seed + 5),
    ]
    return dedupe(items)


def path_for(split: Split, data_dir: Path = DATA_DIR) -> Path:
    return data_dir / f"{split}.jsonl"


def save(items: Iterable[Item], data_dir: Path = DATA_DIR) -> None:
    """Write one JSONL file per split present in ``items``, without Loghub text."""
    data_dir.mkdir(parents=True, exist_ok=True)
    by_split: dict[str, list[str]] = {}
    for item in items:
        stored = item.model_copy(update={"raw": None}) if item.source == "loghub" else item
        by_split.setdefault(item.split, []).append(stored.model_dump_json(exclude_none=True))
    for split, rows in by_split.items():
        path_for(split, data_dir).write_text("".join(r + "\n" for r in rows))  # type: ignore[arg-type]


def load_items_no_text(split: Split, data_dir: Path = DATA_DIR) -> list[Item]:
    """Items as committed: Loghub items have ``raw=None``. Needs no download (CI)."""
    return [Item.model_validate_json(line) for line in path_for(split, data_dir).open()]


def load_items(split: Split, data_dir: Path = DATA_DIR, cache: Path = DEFAULT_CACHE) -> list[Item]:
    """Items of one split with Loghub text restored (downloads the pinned files if needed)."""
    items = load_items_no_text(split, data_dir)
    if any(i.ref for i in items):
        loghub.download(cache)
        files = {s: loghub.read_lines(cache, s) for s in loghub.SHA256}
        for item in items:
            if item.ref is not None:
                w = loghub.Window(item.ref.system, item.ref.start, item.ref.end)
                item.raw = w.text(files[item.ref.system])
    return items


def summary(items: list[Item]) -> dict[str, object]:
    counts: dict[str, int] = {}
    for i in items:
        key = f"{i.split}/{i.source}/{'seen' if i.seen_format else 'unseen'}"
        counts[key] = counts.get(key, 0) + 1
    labelled = sum(1 for i in items if i.label is not None)
    return {"counts": dict(sorted(counts.items())), "labelled": labelled, "total": len(items)}


def write_summary(items: list[Item], data_dir: Path = DATA_DIR) -> None:
    (data_dir / "SUMMARY.json").write_text(json.dumps(summary(items), indent=2) + "\n")


def apply_review(items: list[Item], reviews: dict[str, dict[str, object]]) -> dict[str, object]:
    """Apply human checks of teacher labels: ``{item_id: {"verdict": "ok"|"fix", "label": {...}}}``.

    Checked items get ``label_by="human"``; fixed ones also get the corrected label. Returns
    the label error rate and how often each field was corrected.
    """
    by_id = {i.id: i for i in items}
    fixed = 0
    field_fixes: dict[str, int] = {}
    for item_id, review in reviews.items():
        item = by_id.get(item_id)
        if item is None or item.label is None:
            continue
        if review.get("verdict") == "fix":
            new = SiftFields.model_validate(review["label"])
            changed = [
                f for f in SiftFields.model_fields if getattr(new, f) != getattr(item.label, f)
            ]
            if changed:
                fixed += 1
                for f in changed:
                    field_fixes[f] = field_fixes.get(f, 0) + 1
            item.label = new
        item.label_by = "human"
    checked = sum(1 for i in items if i.label_by == "human")
    return {
        "checked": checked,
        "fixed": fixed,
        "label_error_rate": round(fixed / checked, 4) if checked else None,
        "field_fixes": dict(sorted(field_fixes.items())),
    }
