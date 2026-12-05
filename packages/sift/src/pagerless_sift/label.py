"""Label Loghub windows with a frontier model (the "teacher").

Only Loghub items need this; templated items are labelled by construction. The teacher
gets the same instructions as every model under test, plus notes on Loghub's conventions,
and its labels are marked ``label_by=<model id>`` until a human checks the test split.

Known bias, reported with the results: the teacher is a Gemini model and so is the
frontier row in the benchmark, so on unchecked Loghub items Gemini grades close to itself.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from pagerless_core import ChatMessage, Completion, Role
from pagerless_core.gemini_client import cost_usd as gemini_cost
from pagerless_sift.dataset import Item
from pagerless_sift.schema import SYSTEM_PROMPT, SiftFields, parse_reply, user_prompt

LABELER_NOTES = """\

Labelling notes for raw system logs (these logs have no alert labels):
- service: the program or daemon that wrote the line, lowercase and without pid or \
brackets (for example sshd, kernel, nova-compute, hdfs-datanode, zookeeper, apache, \
spark-executor). When several programs appear, pick the one with the most severe line.
- severity: judge by impact. A routine line, even one that contains the word "failed" \
for a single retried operation, is info or low; repeated failures or a component going \
down is high or critical.
- error_signature: the most specific error text from the worst line, copied verbatim, \
without the timestamp, host, pid, or request ids in front of it."""

Complete = Callable[[list[ChatMessage]], Completion]


@dataclass(frozen=True)
class LabelResult:
    item_id: str
    fields: SiftFields | None
    cost_usd: float
    attempts: int


def label_one(
    item: Item, complete: Complete, model_id: str = "", max_attempts: int = 2
) -> LabelResult:
    assert item.raw is not None
    messages = [
        ChatMessage(role=Role.SYSTEM, content=SYSTEM_PROMPT + LABELER_NOTES),
        ChatMessage(role=Role.USER, content=user_prompt(item.raw)),
    ]
    cost = 0.0
    for attempt in range(1, max_attempts + 1):
        c = complete(messages)
        # Price by the requested model: the API may report a newer served alias.
        cost += c.cost_usd or gemini_cost(model_id, c.input_tokens, c.output_tokens) or 0.0
        fields = parse_reply(c.text)
        if fields is not None:
            return LabelResult(item.id, fields, cost, attempt)
    return LabelResult(item.id, None, cost, max_attempts)


def label_items(
    items: Sequence[Item],
    completes: Sequence[Complete],
    model_id: str,
    on_result: Callable[[LabelResult], None] | None = None,
) -> list[LabelResult]:
    """Label every unlabelled item, one worker per entry in ``completes``."""
    todo = [i for i in items if i.label is None and i.raw is not None]
    by_id = {i.id: i for i in todo}

    def work(idx: int) -> list[LabelResult]:
        out = []
        for item in todo[idx :: len(completes)]:
            r = label_one(item, completes[idx], model_id)
            if r.fields is not None:
                by_id[r.item_id].label = r.fields
                by_id[r.item_id].label_by = model_id
            if on_result:
                on_result(r)
            out.append(r)
        return out

    with ThreadPoolExecutor(len(completes)) as pool:
        results = [r for rs in pool.map(work, range(len(completes))) for r in rs]
    return results


def result_line(r: LabelResult) -> str:
    return json.dumps(
        {
            "id": r.item_id,
            "ok": r.fields is not None,
            "cost_usd": round(r.cost_usd, 6),
            "attempts": r.attempts,
        }
    )
