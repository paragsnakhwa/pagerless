"""Benchmark runner: every system answers the same test items and is scored the same way.

Systems:
- ``rules``: the regex parser, in process.
- ``openai``: any OpenAI-compatible server (vLLM on the GPU machine, llama.cpp's
  ``llama-server`` on the Mac), with or without few-shot examples and with or without
  JSON-schema constrained decoding (``response_format``).
- ``model-client``: a Pagerless ``ModelClient`` (the Gateway when ``PAGERLESS_GATEWAY_URL``
  is set, else Gemini directly), for the frontier row.

Cost per 1,000 items: token prices for API models; for self-hosted models, the GPU's hourly
price times the measured wall time at the run's concurrency.
"""

from __future__ import annotations

import json
import statistics
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from pagerless_core import ChatMessage, ModelClient, Role
from pagerless_sift import dataset, rules
from pagerless_sift.schema import (
    SYSTEM_PROMPT,
    SiftFields,
    json_schema,
    parse_reply,
    target_json,
    user_prompt,
)
from pagerless_sift.score import ItemScore, aggregate, percentile, score_item

FEW_SHOT_IDS = ("tpl-train-0003", "tpl-train-0010", "lh-zookeeper-train-002")
"""Fixed training items shown to prompted models (never test items)."""


@dataclass(frozen=True)
class Reply:
    text: str
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    model: str | None = None
    """The model that actually answered (the Gateway may fall back to another)."""


Predict = Callable[[str], Reply]


def build_messages(raw: str, shots: Sequence[dataset.Item] = ()) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for shot in shots:
        assert shot.raw is not None and shot.label is not None
        messages.append({"role": "user", "content": user_prompt(shot.raw)})
        messages.append({"role": "assistant", "content": target_json(shot.label)})
    messages.append({"role": "user", "content": user_prompt(raw)})
    return messages


def few_shot_items() -> list[dataset.Item]:
    by_id = {i.id: i for i in dataset.load_items("train")}
    return [by_id[i] for i in FEW_SHOT_IDS if i in by_id]


def rules_predictor() -> Predict:
    def predict(raw: str) -> Reply:
        t0 = time.perf_counter()
        fields = rules.parse(raw)
        return Reply(target_json(fields), (time.perf_counter() - t0) * 1000)

    return predict


def openai_predictor(
    base_url: str,
    model: str,
    *,
    constrained: bool,
    shots: Sequence[dataset.Item] = (),
    max_tokens: int = 384,
    http: httpx.Client | None = None,
) -> Predict:
    client = http or httpx.Client(base_url=base_url.rstrip("/"), timeout=httpx.Timeout(300.0))

    def predict(raw: str) -> Reply:
        body: dict[str, Any] = {
            "model": model,
            "messages": build_messages(raw, shots),
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        if constrained:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "incident", "schema": json_schema(), "strict": True},
            }
        t0 = time.perf_counter()
        r = client.post("/v1/chat/completions", json=body)
        latency = (time.perf_counter() - t0) * 1000
        r.raise_for_status()
        data = r.json()
        usage = data.get("usage") or {}
        return Reply(
            text=data["choices"][0]["message"]["content"] or "",
            latency_ms=latency,
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
        )

    return predict


def model_client_predictor(
    client: ModelClient,
    model: str,
    shots: Sequence[dataset.Item] = (),
    price: tuple[float, float] | None = None,
) -> Predict:
    """``price`` (USD per million input, output tokens) is used when the client reports no
    cost, e.g. when the provider serves a newer model alias than its price table lists."""

    def predict(raw: str) -> Reply:
        msgs = [
            ChatMessage(role=Role(m["role"]), content=m["content"])
            for m in build_messages(raw, shots)
        ]
        c = client.complete(msgs, model=model, max_tokens=2048)
        cost = c.cost_usd
        if cost is None and price is not None:
            cost = (c.input_tokens * price[0] + c.output_tokens * price[1]) / 1_000_000
        return Reply(c.text, c.latency_ms, c.input_tokens, c.output_tokens, cost, c.model)

    return predict


@dataclass
class ItemResult:
    id: str
    group: str
    injected: bool
    reply: str
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    score: ItemScore
    error: str | None = None
    model: str | None = None


def group_of(item: dataset.Item) -> str:
    return f"{item.source}-{'seen' if item.seen_format else 'unseen'}"


@dataclass
class Run:
    system: str
    config: dict[str, Any]
    items: list[ItemResult] = field(default_factory=list)
    wall_s: float = 0.0

    def summary(self, gpu_usd_per_hour: float | None = None) -> dict[str, Any]:
        scores = [r.score for r in self.items]
        groups: dict[str, list[ItemScore]] = {}
        for r in self.items:
            groups.setdefault(r.group, []).append(r.score)
            if r.injected:
                groups.setdefault("injected", []).append(r.score)
        known = [r.score for r in self.items if r.group.endswith("-seen")]
        unseen = [r.score for r in self.items if r.group.endswith("-unseen")]
        latencies = [r.latency_ms for r in self.items if r.error is None]
        n = len(self.items)
        costs = [r.cost_usd for r in self.items if r.cost_usd is not None]
        if gpu_usd_per_hour is not None and n:
            per_1k = gpu_usd_per_hour * self.wall_s / 3600 / n * 1000
        elif costs:
            per_1k = statistics.fmean(costs) * 1000
        else:
            per_1k = 0.0
        return {
            "system": self.system,
            "config": self.config,
            "n": n,
            "errors": sum(1 for r in self.items if r.error),
            "served_by": dict(Counter(r.model for r in self.items if r.model)),
            "overall": aggregate(scores).as_dict(),
            "seen_formats": aggregate(known).as_dict(),
            "unseen_formats": aggregate(unseen).as_dict(),
            "groups": {g: aggregate(s).as_dict() for g, s in sorted(groups.items())},
            "latency_ms": {
                "p50": round(percentile(latencies, 50), 1),
                "p95": round(percentile(latencies, 95), 1),
            },
            "wall_s": round(self.wall_s, 1),
            "usd_per_1k": round(per_1k, 4),
            "output_tokens_mean": round(statistics.fmean([r.output_tokens for r in self.items]), 1)
            if n
            else 0,
        }


def run(
    system: str,
    predict: Predict,
    items: Sequence[dataset.Item],
    *,
    concurrency: int = 1,
    config: dict[str, Any] | None = None,
) -> Run:
    """Score ``predict`` on ``items``. A request error scores the item as invalid output."""

    def one(item: dataset.Item) -> ItemResult:
        assert item.raw is not None and item.label is not None
        try:
            reply = predict(item.raw)
            error = None
        except Exception as e:
            reply, error = Reply("", 0.0), f"{type(e).__name__}: {e}"[:300]
        parsed: SiftFields | None = parse_reply(reply.text)
        return ItemResult(
            id=item.id,
            group=group_of(item),
            injected=item.injected,
            reply=reply.text,
            latency_ms=reply.latency_ms,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            cost_usd=reply.cost_usd,
            score=score_item(parsed, item.label),
            error=error,
            model=reply.model,
        )

    labelled = [i for i in items if i.label is not None]
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max(1, concurrency)) as pool:
        results = list(pool.map(one, labelled))
    return Run(system=system, config=config or {}, items=results, wall_s=time.perf_counter() - t0)


def load_run(path: Path, items: Sequence[dataset.Item]) -> Run:
    """A saved run, re-scored against the current labels of ``items`` (replies are kept, so
    a label fix never needs a new model call). Items no longer in ``items`` are dropped."""
    data = json.loads(path.read_text())
    summary = data["summary"]
    by_id = {i.id: i for i in items if i.label is not None}
    results = []
    for rec in data["items"]:
        item = by_id.get(rec["id"])
        if item is None or item.label is None:
            continue
        results.append(
            ItemResult(
                id=rec["id"],
                group=group_of(item),
                injected=item.injected,
                reply=rec["reply"],
                latency_ms=rec["latency_ms"],
                input_tokens=rec.get("input_tokens", 0),
                output_tokens=rec["output_tokens"],
                cost_usd=rec["cost_usd"],
                score=score_item(parse_reply(rec["reply"]), item.label),
                error=rec["error"],
                model=rec.get("model"),
            )
        )
    wall = float(data.get("wall_s", summary.get("wall_s", 0.0)))
    return Run(system=summary["system"], config=summary["config"], items=results, wall_s=wall)


def retry_errors(previous: Run, predict: Predict, items: Sequence[dataset.Item]) -> Run:
    """Re-run only the items that failed with a request error (e.g. a 429) and merge."""
    failed = {r.id for r in previous.items if r.error}
    again = {
        r.id: r for r in run(previous.system, predict, [i for i in items if i.id in failed]).items
    }
    merged = [again.get(r.id, r) for r in previous.items]
    return Run(previous.system, previous.config, merged, previous.wall_s)


def save_run(r: Run, path: Path, gpu_usd_per_hour: float | None = None) -> dict[str, Any]:
    summary = r.summary(gpu_usd_per_hour)
    payload = {
        "summary": summary,
        "wall_s": r.wall_s,
        "items": [
            {
                "id": i.id,
                "group": i.group,
                "injected": i.injected,
                "reply": i.reply,
                "latency_ms": round(i.latency_ms, 1),
                "input_tokens": i.input_tokens,
                "output_tokens": i.output_tokens,
                "cost_usd": i.cost_usd,
                "model": i.model,
                "error": i.error,
                "score": {**i.score.__dict__, "key_fields": i.score.key_fields},
            }
            for i in r.items
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # Summary indented for review; one line per item keeps the committed file small.
    rows: list[dict[str, Any]] = payload.pop("items")  # type: ignore[assignment]
    items = ",\n".join("  " + json.dumps(i) for i in rows)
    head = json.dumps(payload, indent=1)[:-2]
    path.write_text(f'{head},\n "items": [\n{items}\n ]\n}}\n')
    return summary


def results_table(summaries: Sequence[dict[str, Any]]) -> str:
    """Markdown table: one row per system."""
    head = (
        "| System | Valid JSON | Field acc. (all) | Field acc. (seen formats) | "
        "Field acc. (unseen formats) | Key fields exact | Symptom F1 | p50 / p95 ms | $ / 1k |"
    )
    lines = [head, "|" + "---|" * 9]
    for s in summaries:
        o, k, u = s["overall"], s["seen_formats"], s["unseen_formats"]
        lat = s["latency_ms"]
        lines.append(
            f"| {s['system']} | {o['valid_json']:.1%} | {o['field_accuracy']:.1%} | "
            f"{k['field_accuracy']:.1%} | {u['field_accuracy']:.1%} | {o['key_fields']:.1%} | "
            f"{o['symptom_f1']:.2f} | {lat['p50']:.0f} / {lat['p95']:.0f} | "
            f"{s['usd_per_1k']:.3f} |"
        )
    return "\n".join(lines)
