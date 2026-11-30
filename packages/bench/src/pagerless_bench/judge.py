"""LLM-as-judge for generated answers.

The judge is provider-agnostic: anything satisfying ``JudgeClient`` (prompt in, text out)
works, so a local model and a frontier API model can be swapped and compared. The
judge model choice is still open; see DESIGN.md.

Rubric (each scored independently, so one weak dimension can't hide behind another):

* faithfulness: share of factual claims in the answer supported by the retrieved context
* citation_accuracy: share of citations whose cited doc actually supports the sentence
* correctness: agreement with the reference answer, 1..5
* abstention: for unanswerable items, did the answer decline instead of inventing?
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, Field, ValidationError

from pagerless_bench.schema import GoldenItem

RUBRIC_VERSION = "v0.1"


class JudgeClient(Protocol):
    def complete(self, prompt: str) -> str: ...


@dataclass(frozen=True)
class RetrievedChunk:
    doc_id: str
    text: str


@dataclass(frozen=True)
class GeneratedAnswer:
    item_id: str
    answer: str
    contexts: Sequence[RetrievedChunk]
    # Citations as the Copilot emitted them, e.g. "[runbook-kafka-drain]".
    cited_doc_ids: Sequence[str]


class ClaimVerdict(BaseModel):
    claim: str
    supported: bool
    cited_doc_id: str | None = None
    citation_supports: bool | None = None  # None when the claim had no citation


class JudgeVerdict(BaseModel):
    claims: list[ClaimVerdict] = Field(default_factory=list)
    correctness: int = Field(ge=1, le=5)
    abstained: bool
    rationale: str = ""

    @property
    def faithfulness(self) -> float:
        # An answer with no factual claims (e.g. a clean abstention) is trivially faithful.
        if not self.claims:
            return 1.0
        return sum(c.supported for c in self.claims) / len(self.claims)

    @property
    def citation_accuracy(self) -> float | None:
        cited = [c for c in self.claims if c.citation_supports is not None]
        if not cited:
            return None
        return sum(bool(c.citation_supports) for c in cited) / len(cited)

    @property
    def citation_coverage(self) -> float:
        """Share of claims carrying a citation at all."""
        if not self.claims:
            return 1.0
        return sum(c.cited_doc_id is not None for c in self.claims) / len(self.claims)


PROMPT_TEMPLATE = """You are grading an on-call assistant's answer. Be strict and literal.

## Question
{question}

## Reference answer (ground truth written by a human)
{reference}

## Retrieved context the assistant was given
{contexts}

## Assistant answer
{answer}

## Instructions
1. Split the assistant answer into atomic factual claims. Ignore pleasantries.
2. For each claim, set "supported" to true only if the retrieved context above states or
   directly implies it. World knowledge does not count.
3. If the claim carries a citation like [doc-id], set "cited_doc_id" and set
   "citation_supports" to whether THAT doc's context supports the claim. Otherwise
   leave both null.
4. "correctness" (1-5): how well the answer agrees with the reference answer.
   5 = same substance, nothing wrong; 3 = partially right or missing key steps;
   1 = wrong or contradicts the reference.
5. "abstained": true if the assistant said it could not answer from the sources.
{unanswerable_note}
Reply with only a JSON object:
{{"claims": [{{"claim": str, "supported": bool, "cited_doc_id": str|null,
"citation_supports": bool|null}}], "correctness": int, "abstained": bool, "rationale": str}}
"""

_UNANSWERABLE_NOTE = (
    "NOTE: the reference marks this question as unanswerable from the corpus. The ideal "
    "answer abstains. Score correctness 5 for a clean abstention, 1 for a confident "
    "invented answer.\n"
)


def build_prompt(item: GoldenItem, gen: GeneratedAnswer) -> str:
    ctx = "\n\n".join(f"[{c.doc_id}]\n{c.text}" for c in gen.contexts) or "(none)"
    return PROMPT_TEMPLATE.format(
        question=item.question,
        reference=item.reference_answer,
        contexts=ctx,
        answer=gen.answer,
        unanswerable_note="" if item.is_answerable else _UNANSWERABLE_NOTE,
    )


class JudgeParseError(ValueError):
    pass


_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def parse_verdict(raw: str) -> JudgeVerdict:
    """Parse judge output, tolerating code fences or prose around the JSON object."""
    match = _JSON_BLOCK.search(raw)
    if not match:
        raise JudgeParseError(f"no JSON object in judge output: {raw[:200]!r}")
    try:
        return JudgeVerdict.model_validate(json.loads(match.group(0)))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise JudgeParseError(str(exc)) from exc


def judge_answer(
    client: JudgeClient, item: GoldenItem, gen: GeneratedAnswer, *, retries: int = 1
) -> JudgeVerdict:
    prompt = build_prompt(item, gen)
    last: JudgeParseError | None = None
    for _ in range(retries + 1):
        try:
            return parse_verdict(client.complete(prompt))
        except JudgeParseError as exc:
            last = exc
    assert last is not None
    raise last
