"""``pagerless-sift`` command line: build data, label it, train, evaluate."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

from pagerless_sift import dataset


def _build(args: argparse.Namespace) -> int:
    items = dataset.build(cache=args.cache, seed=args.seed)
    dataset.save(items, args.data_dir)
    dataset.write_summary(items, args.data_dir)
    print(json.dumps(dataset.summary(items), indent=2))
    return 0


def _label(args: argparse.Namespace) -> int:
    from pagerless_core import ChatMessage, Completion
    from pagerless_core.gemini_client import GeminiModelClient
    from pagerless_sift.label import label_items, result_line

    items = [
        i
        for split in ("train", "val", "test")
        for i in dataset.load_items(split, args.data_dir, args.cache)
    ]
    if args.limit:
        todo_ids = {i.id for i in items if i.label is None}
        keep = set(sorted(todo_ids)[: args.limit])
        pending = [i for i in items if i.id in keep]
    else:
        pending = items
    clients = [
        GeminiModelClient(rpm=args.rpm / args.workers, thinking_level="low")
        for _ in range(args.workers)
    ]

    def make(c: GeminiModelClient):  # type: ignore[no-untyped-def]
        def complete(messages: list[ChatMessage]) -> Completion:
            return c.complete_model(messages, model_id=args.model, max_tokens=2048)

        return complete

    lock = threading.Lock()
    done = [0, 0.0]
    log = (args.data_dir / "labels.log").open("a")

    def on_result(r):  # type: ignore[no-untyped-def]
        with lock:
            done[0] += 1
            done[1] += r.cost_usd
            log.write(result_line(r) + "\n")
            if done[0] % 50 == 0:
                dataset.save(items, args.data_dir)
                print(f"{done[0]} labelled, ${done[1]:.3f}", file=sys.stderr, flush=True)

    results = label_items(pending, [make(c) for c in clients], args.model, on_result)
    dataset.save(items, args.data_dir)
    dataset.write_summary(items, args.data_dir)
    failed = [r.item_id for r in results if r.fields is None]
    print(
        json.dumps(
            {
                "labelled": len(results) - len(failed),
                "failed": failed,
                "cost_usd": round(done[1], 4),
            }
        )
    )
    return 0


def _eval(args: argparse.Namespace) -> int:
    from pagerless_sift import evaluate

    items = dataset.load_items(args.split, args.data_dir, args.cache)
    if args.limit:
        items = items[: args.limit]
    shots = evaluate.few_shot_items() if args.few_shot else []
    skip = ("func", "data_dir", "cache", "out")
    config = {k: v for k, v in vars(args).items() if k not in skip}
    if args.system == "rules":
        predict = evaluate.rules_predictor()
    elif args.system == "openai":
        if not args.base_url:
            raise SystemExit("--base-url is required for --system openai")
        predict = evaluate.openai_predictor(
            args.base_url, args.model, constrained=args.constrained, shots=shots
        )
    else:
        from pagerless_core.gateway_client import GatewayModelClient, gateway_url
        from pagerless_core.gemini_client import GeminiModelClient

        client = GatewayModelClient() if gateway_url() else GeminiModelClient(rpm=args.rpm)
        config["via"] = "gateway" if gateway_url() else "gemini-direct"
        from pagerless_core.gemini_client import PRICES_PER_MTOK

        price = PRICES_PER_MTOK.get(args.price_model) if args.price_model else None
        config["price_per_mtok"] = price
        predict = evaluate.model_client_predictor(client, args.model, shots, price)
    if args.retry_errors and args.out.exists():
        run = evaluate.retry_errors(evaluate.load_run(args.out, items), predict, items)
    else:
        run = evaluate.run(args.name, predict, items, concurrency=args.concurrency, config=config)
    summary = evaluate.save_run(run, args.out, args.gpu_usd_per_hour)
    print(
        json.dumps(
            {
                k: summary[k]
                for k in (
                    "system",
                    "n",
                    "errors",
                    "overall",
                    "unseen_formats",
                    "latency_ms",
                    "usd_per_1k",
                )
            },
            indent=1,
        )
    )
    return 0


def _apply_review(args: argparse.Namespace) -> int:
    reviews = {f.stem: json.loads(f.read_text()) for f in sorted(args.reviews.glob("*.json"))}
    reviews = {k: v.get("data", v) for k, v in reviews.items()}
    items = dataset.load_items_no_text("test", args.data_dir)
    report = dataset.apply_review(items, reviews)
    dataset.save(items, args.data_dir)
    (args.data_dir / "REVIEW.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0


def _rescore(args: argparse.Namespace) -> int:
    from pagerless_sift import evaluate

    items = dataset.load_items_no_text("test", args.data_dir)
    for path in args.runs:
        old = json.loads(path.read_text())["summary"]
        run = evaluate.load_run(path, items)
        evaluate.save_run(run, path, old["config"].get("gpu_usd_per_hour"))
        print(f"{path}: rescored {len(run.items)} items")
    return 0


def _table(args: argparse.Namespace) -> int:
    from pagerless_sift import evaluate

    summaries = [json.loads(p.read_text())["summary"] for p in args.runs]
    print(evaluate.results_table(summaries))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pagerless-sift")
    p.add_argument("--data-dir", type=Path, default=dataset.DATA_DIR)
    p.add_argument("--cache", type=Path, default=dataset.DEFAULT_CACHE)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build-data", help="generate templated items and sample Loghub windows")
    b.add_argument("--seed", type=int, default=0)
    b.set_defaults(func=_build)

    lab = sub.add_parser("label", help="label Loghub items with Gemini (needs GEMINI_API_KEY)")
    lab.add_argument("--model", default="gemini-3.5-flash")
    lab.add_argument("--workers", type=int, default=6)
    lab.add_argument("--rpm", type=float, default=300)
    lab.add_argument("--limit", type=int, default=0, help="label only this many (0 = all)")
    lab.set_defaults(func=_label)

    e = sub.add_parser("eval", help="score one system on a split")
    e.add_argument("--name", required=True, help="row name in the results table")
    e.add_argument("--system", choices=["rules", "openai", "model-client"], required=True)
    e.add_argument("--split", default="test", choices=["train", "val", "test"])
    e.add_argument("--base-url", help="OpenAI-compatible server, for --system openai")
    e.add_argument("--model", default="sift", help="model name (server model or logical name)")
    e.add_argument("--constrained", action="store_true", help="JSON-schema constrained decoding")
    e.add_argument("--few-shot", action="store_true", help="add 3 fixed training examples")
    e.add_argument("--concurrency", type=int, default=1)
    e.add_argument("--rpm", type=float, default=300, help="Gemini requests/min when direct")
    e.add_argument("--price-model", help="Gemini price row to use if no cost is reported")
    e.add_argument("--gpu-usd-per-hour", type=float, help="price self-hosted rows by GPU time")
    e.add_argument("--limit", type=int, default=0)
    e.add_argument("--out", type=Path, required=True)
    e.add_argument("--retry-errors", action="store_true", help="re-run failed items in --out")
    e.set_defaults(func=_eval)

    rv = sub.add_parser("apply-review", help="apply human label checks to the test split")
    rv.add_argument("reviews", type=Path, help="directory of <item-id>.json review files")
    rv.set_defaults(func=_apply_review)

    rs = sub.add_parser("rescore", help="re-score saved runs against current test labels")
    rs.add_argument("runs", type=Path, nargs="+")
    rs.set_defaults(func=_rescore)

    t = sub.add_parser("table", help="markdown results table from saved runs")
    t.add_argument("runs", type=Path, nargs="+")
    t.set_defaults(func=_table)

    args = p.parse_args(argv)
    result: int = args.func(args)
    return result
