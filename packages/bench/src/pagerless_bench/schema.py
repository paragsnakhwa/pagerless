"""Golden set schema.

One golden item per line in a JSONL file. Each item is a question an on-call engineer
would plausibly ask, a reference answer, and the source documents (with graded
relevance) that a good retriever should surface.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class Category(StrEnum):
    """What kind of retrieval/reasoning the question exercises."""

    RUNBOOK_LOOKUP = "runbook_lookup"  # "How do I drain a Kafka broker?" -> one runbook
    POSTMORTEM_FACT = "postmortem_fact"  # "What caused the 2021 Fastly outage?"
    MULTI_HOP = "multi_hop"  # needs 2+ docs combined
    SYMPTOM_TO_CAUSE = "symptom_to_cause"  # alert/symptom text -> likely causes + runbook
    UNANSWERABLE = "unanswerable"  # corpus has no answer; correct behavior is to abstain


class Difficulty(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class AuthoringMethod(StrEnum):
    HAND_WRITTEN = "hand_written"
    LLM_DRAFTED_HUMAN_REVIEWED = "llm_drafted_human_reviewed"
    MINED_FROM_DOC = "mined_from_doc"  # e.g. a postmortem's own "what happened" section
    LLM_DRAFTED = "llm_drafted"  # model-written, not yet reviewed by a human (see reviewed)


class Split(StrEnum):
    """dev is used while tuning; test is held out and only reported."""

    DEV = "dev"
    TEST = "test"


class SourceRef(BaseModel):
    """A document (optionally a span within it) that supports the reference answer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    doc_id: str = Field(min_length=1, description="Stable corpus document id.")
    # Graded relevance for nDCG: 3 = primary answer source, 2 = strongly supporting,
    # 1 = tangentially useful. 0 is never stored (absence means irrelevant).
    relevance: int = Field(default=3, ge=1, le=3)
    # Optional verbatim quote from the doc that grounds the answer. Lets us re-anchor
    # to chunks after re-chunking, and gives the judge something concrete.
    evidence: str | None = None


class Provenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: AuthoringMethod
    author: str = "parag"
    created: date
    reviewed: bool = False
    notes: str | None = None


class GoldenItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    question: str = Field(min_length=8)
    reference_answer: str = Field(min_length=1)
    sources: list[SourceRef] = Field(default_factory=list)
    category: Category
    difficulty: Difficulty = Difficulty.MEDIUM
    tags: list[str] = Field(default_factory=list)
    split: Split = Split.DEV
    provenance: Provenance

    @model_validator(mode="after")
    def _check_sources(self) -> GoldenItem:
        if self.category is Category.UNANSWERABLE:
            if self.sources:
                raise ValueError("unanswerable items must not list sources")
        elif not self.sources:
            raise ValueError("answerable items need at least one source")
        if self.category is Category.MULTI_HOP and len({s.doc_id for s in self.sources}) < 2:
            raise ValueError("multi_hop items need sources from at least 2 docs")
        doc_ids = [s.doc_id for s in self.sources]
        if len(doc_ids) != len(set(doc_ids)):
            raise ValueError("duplicate doc_id in sources; merge them into one SourceRef")
        return self

    @property
    def is_answerable(self) -> bool:
        return self.category is not Category.UNANSWERABLE

    def relevance_map(self) -> dict[str, int]:
        """doc_id -> graded relevance, the input the retrieval metrics expect."""
        return {s.doc_id: s.relevance for s in self.sources}


class GoldenSetError(ValueError):
    """Raised with every problem found, so authors can fix a file in one pass."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("\n".join(problems))


def read_manifest(path: Path) -> set[str]:
    """Doc ids from a corpus manifest: one id per line, optionally followed by a tab and hash."""
    return {
        line.split("\t", 1)[0].strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def load_golden_set(path: Path, *, known_doc_ids: set[str] | None = None) -> list[GoldenItem]:
    """Load and validate a JSONL golden set.

    If ``known_doc_ids`` is given (the corpus manifest), every source must exist in it.
    That catches the most common rot: a doc was renamed or dropped from the corpus.
    """
    items: list[GoldenItem] = []
    problems: list[str] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        try:
            items.append(GoldenItem.model_validate(json.loads(line)))
        except json.JSONDecodeError as exc:
            problems.append(f"line {lineno}: invalid JSON: {exc.msg}")
        except ValidationError as exc:
            for err in exc.errors():
                loc = ".".join(str(p) for p in err["loc"]) or "<item>"
                problems.append(f"line {lineno}: {loc}: {err['msg']}")

    dupes = [i for i, n in Counter(it.id for it in items).items() if n > 1]
    problems.extend(f"duplicate id: {d}" for d in sorted(dupes))

    if known_doc_ids is not None:
        for it in items:
            for s in it.sources:
                if s.doc_id not in known_doc_ids:
                    problems.append(f"{it.id}: unknown doc_id {s.doc_id!r}")

    if problems:
        raise GoldenSetError(problems)
    return items


def coverage_report(items: list[GoldenItem]) -> dict[str, dict[str, int]]:
    """Counts by category and difficulty, to check the set is balanced."""
    return {
        "category": dict(Counter(it.category.value for it in items)),
        "difficulty": dict(Counter(it.difficulty.value for it in items)),
        "method": dict(Counter(it.provenance.method.value for it in items)),
        "split": dict(Counter(it.split.value for it in items)),
    }
