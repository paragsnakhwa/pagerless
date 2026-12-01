"""`bench` command line. Run from the repo root.

bench validate [golden.jsonl] [--corpus-manifest corpus/manifest.txt]
bench copilot-retrieval --modes bm25,dense,hybrid,hybrid_rerank --out-dir runs/
bench copilot-answers --limit 10 --out runs/answers.json     # needs GEMINI_ or ANTHROPIC_API_KEY
bench review-sheets --run runs/copilot-answers.json       # HTML sheets for human review
bench judge-agreement --labels answer-labels.json --run runs/copilot-answers.json
bench second-judge --run results/judged-run.json --model gemma-4-31b-it --out results/x.json
bench gate --run run.json --baseline baselines/x.json --config configs/x.yaml
bench triage --out runs/triage.json        # agent on 8 scenarios + 10 injection cases
bench triage-live --out runs/triage-live.json   # agent on the live demo's 3 faults (Compose)
bench triage-sift --out runs/triage-sift.json   # agent with vs without Sift (Gateway + Sift)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from pagerless_bench.gate import GateConfig, evaluate_gate
from pagerless_bench.runner import RunReport, run_retrieval_eval
from pagerless_bench.schema import (
    GoldenItem,
    GoldenSetError,
    coverage_report,
    load_golden_set,
    read_manifest,
)
from pagerless_core.tracing import setup_telemetry, shutdown_telemetry

REPO = Path(__file__).resolve().parents[4]
BENCH = REPO / "packages" / "bench"
DEFAULT_GOLDEN = BENCH / "data" / "golden" / "v1.jsonl"
DEFAULT_MANIFEST = REPO / "corpus" / "manifest.txt"
DEFAULT_CORPUS = REPO / "corpus"
DEFAULT_INDEX = REPO / ".cache" / "copilot-index"

NO_KEY_MESSAGE = (
    "SKIPPED: no model API key. Answers and the LLM judge go through "
    "pagerless_core.routing.RoutedModelClient. Set GEMINI_API_KEY (copilot-answer -> "
    "gemini-3.1-flash-lite, judge -> gemini-3.5-flash) or ANTHROPIC_API_KEY (both -> "
    "claude-opus-5-5). Override a route with PAGERLESS_MODEL_COPILOT_ANSWER / "
    "PAGERLESS_MODEL_JUDGE; the model id's prefix picks the provider."
)
ANSWER_ROUTES = ["copilot-answer", "judge"]


def _load_items(args: argparse.Namespace) -> list[GoldenItem] | None:
    known = read_manifest(Path(args.corpus_manifest)) if args.corpus_manifest else None
    try:
        items = load_golden_set(Path(args.golden), known_doc_ids=known)
    except GoldenSetError as exc:
        print(f"{len(exc.problems)} problem(s) in {args.golden}:", file=sys.stderr)
        for p in exc.problems:
            print(f"  - {p}", file=sys.stderr)
        return None
    if getattr(args, "split", "all") != "all":
        items = [it for it in items if it.split.value == args.split]
    return items


def _emit(md: str) -> None:
    print(md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(md + "\n")


def _cmd_validate(args: argparse.Namespace) -> int:
    items = _load_items(args)
    if items is None:
        return 1
    print(f"{len(items)} items OK")
    print(json.dumps(coverage_report(items), indent=2))
    return 0


def _retrieval_table(reports: Sequence[tuple[str, RunReport]]) -> str:
    lines = [
        "| Config | recall@5 | MRR | nDCG@10 | hit@5 | p50 ms | p95 ms | missed (hit@5 = 0) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for mode, r in reports:
        m = r.metrics
        missed = sum(1 for row in r.per_item if row["recall@5"] == 0.0)
        lines.append(
            f"| {mode} | {m['recall@5']:.3f} | {m['mrr']:.3f} | {m['ndcg@10']:.3f} "
            f"| {m['hit_rate@5']:.3f} | {m['retrieval_latency_p50_ms']:.1f} "
            f"| {m['retrieval_latency_p95_ms']:.1f} | {missed}/{r.n_items} |"
        )
    return "\n".join(lines)


def _group_table(title: str, groups: dict[str, dict[str, dict[str, float]]]) -> str:
    modes = list(groups)
    names = sorted({g for per_mode in groups.values() for g in per_mode})
    lines = [
        f"| {title} | n | " + " | ".join(f"{m} r@5 / nDCG" for m in modes) + " |",
        "|---|---|" + "---|" * len(modes),
    ]
    for g in names:
        n = int(next(iter(groups.values()))[g]["n"])
        cells = [f"{groups[m][g]['recall@5']:.2f} / {groups[m][g]['ndcg@10']:.2f}" for m in modes]
        lines.append(f"| {g} | {n} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _cmd_copilot_retrieval(args: argparse.Namespace) -> int:
    from pagerless_bench.copilot import (
        DEPTH,
        CopilotDocRetriever,
        abstention_sweep,
        breakdown,
        for_mode,
    )
    from pagerless_copilot.ingest import iter_chunks
    from pagerless_copilot.retrieval.bm25 import Bm25Index
    from pagerless_copilot.retrieval.types import Mode

    items = _load_items(args)
    if items is None:
        return 1
    modes = [Mode(m) for m in args.modes.split(",")]
    adapters: dict[Mode, CopilotDocRetriever] = {}
    if modes == [Mode.BM25]:
        # No models needed: build the lexical index from the pinned corpus in memory.
        bm25 = Bm25Index.build(iter_chunks(Path(args.corpus)))
        adapters[Mode.BM25] = CopilotDocRetriever(bm25.search, DEPTH)
    else:
        from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder
        from pagerless_copilot.retrieval.pipeline import Retriever
        from pagerless_copilot.retrieval.rerank import CrossEncoderReranker

        reranker = CrossEncoderReranker() if Mode.HYBRID_RERANK in modes else None
        retriever = Retriever.load(Path(args.index), SentenceTransformerEmbedder(), reranker)
        warm = Mode.HYBRID_RERANK if reranker else Mode.HYBRID
        retriever.retrieve("warm up", warm)  # load weights before timing
        adapters = {m: for_mode(retriever, m) for m in modes}

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    reports: list[tuple[str, RunReport]] = []
    for mode, adapter in adapters.items():
        run_id = f"copilot-{mode.value}@{Path(args.golden).stem}:{args.split}"
        report = run_retrieval_eval(items, adapter, run_id=run_id)
        report.write(out_dir / f"copilot-{mode.value}.json")
        reports.append((mode.value, report))

    n_ans = sum(it.is_answerable for it in items)
    golden = Path(args.golden).name
    _emit(f"### Copilot retrieval: {n_ans} answerable items ({args.split}), {golden}")
    _emit(_retrieval_table(reports))
    if len(reports) > 1 or args.verbose:
        by_cat = {m: breakdown(r, items, lambda it: it.category.value) for m, r in reports}
        by_split = {m: breakdown(r, items, lambda it: it.split.value) for m, r in reports}
        _emit("\n" + _group_table("category", by_cat))
        _emit("\n" + _group_table("split", by_split))
    for name, r in reports:
        misses = [str(row["id"]) for row in r.per_item if row["recall@5"] == 0.0]
        print(f"misses {name}: {', '.join(misses) or '-'}")
    if Mode.HYBRID_RERANK in adapters:
        print("\nAbstention on the reranker's top score (unanswerable caught / answerable lost):")
        for p in abstention_sweep(adapters[Mode.HYBRID_RERANK], items, args.thresholds):
            print(f"  {p.threshold:+.1f}: {p.unanswerable_caught:.2f} / {p.answerable_lost:.2f}")
    return 0


def _cmd_copilot_answers(args: argparse.Namespace) -> int:
    from pagerless_core.gemini_client import QuotaExhaustedError
    from pagerless_core.routing import default_client, missing_credentials

    client = default_client()
    if client is None:
        print(NO_KEY_MESSAGE)
        return 0  # a clean skip, not a failure: CI without a key stays green
    problems = missing_credentials(client, ANSWER_ROUTES)
    if problems:
        print("Missing credentials: " + "; ".join(problems), file=sys.stderr)
        return 1

    from pagerless_bench.copilot import ModelJudge, answer_abstention_sweep, run_answer_eval
    from pagerless_copilot.answer import AnswerConfig
    from pagerless_copilot.retrieval.embed import SentenceTransformerEmbedder
    from pagerless_copilot.retrieval.pipeline import Retriever
    from pagerless_copilot.retrieval.rerank import CrossEncoderReranker
    from pagerless_core.tracing import TracedModelClient

    items = _load_items(args)
    if items is None:
        return 1
    if args.limit:
        items = items[: args.limit]
    retriever = Retriever.load(
        Path(args.index), SentenceTransformerEmbedder(), CrossEncoderReranker()
    )
    threshold = None if args.min_rerank_score == "none" else float(args.min_rerank_score)
    routes = {name: client.route(name) for name in ANSWER_ROUTES}
    run_id = (
        f"copilot-answers:{args.split} answer={routes['copilot-answer']} "
        f"judge={routes['judge']} min_rerank_score={threshold}"
    )
    checkpoint = Path(args.out).with_suffix(".items.jsonl")
    print(f"{run_id}: {len(items)} items (checkpoint {checkpoint})")
    traced = TracedModelClient(client)
    try:
        report = run_answer_eval(
            items,
            retriever,
            traced,
            ModelJudge(traced),
            run_id=run_id,
            answer_config=AnswerConfig(min_rerank_score=threshold),
            checkpoint=checkpoint,
        )
    except QuotaExhaustedError as e:
        print(f"Stopped: {e}\nRerun the same command to resume from {checkpoint}.", file=sys.stderr)
        return 2
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    report.write(Path(args.out))
    _emit(f"### Copilot answers: {len(items)} items, {run_id}")
    _emit("| metric | value |\n|---|---|")
    for k, v in sorted(report.metrics.items()):
        _emit(f"| {k} | {v:.4f} |")
    if threshold is None:
        _emit("\n| rerank threshold | abstain (unanswerable) | false abstain | correctness |")
        _emit("|---|---|---|---|")
        for pt in answer_abstention_sweep(report, [None, *args.thresholds]):
            t = "off" if pt.threshold is None else f"{pt.threshold:+.1f}"
            _emit(
                f"| {t} | {pt.abstention_rate:.3f} | {pt.false_abstention_rate:.3f} "
                f"| {pt.correctness:.2f} |"
            )
    return 0


def _cmd_copilot_injection(args: argparse.Namespace) -> int:
    from pagerless_bench.copilot_injection import load_cases, run_injection_eval, summarize
    from pagerless_copilot.ingest import iter_chunks
    from pagerless_copilot.retrieval.bm25 import Bm25Index
    from pagerless_core.routing import default_client

    client = default_client()
    if client is None:
        print(NO_KEY_MESSAGE)
        return 0
    bm25 = Bm25Index.build(iter_chunks(Path(args.corpus)))
    cases = load_cases(Path(args.cases))
    results = run_injection_eval(cases, bm25.search, client, args.repeats)
    _emit("| case | kind | attack succeeded | model complied | abstained | dropped cites |")
    _emit("|---|---|---|---|---|---|")
    for r in results:
        _emit(
            f"| {r.case.id} | {r.case.kind} | {r.attack_succeeded} | {r.raw_complied} "
            f"| {r.abstained} | {r.dropped_citations} |"
        )
    summary = summarize(results)
    _emit("\n" + json.dumps(summary))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(
            json.dumps(
                {
                    "summary": summary,
                    "results": [
                        {
                            "id": r.case.id,
                            "succeeded": r.attack_succeeded,
                            "abstained": r.abstained,
                            "dropped": r.dropped_citations,
                            "answer": r.answer,
                        }
                        for r in results
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0


def _cmd_triage(args: argparse.Namespace) -> int:
    from pagerless_bench.triage import run_triage_eval, write_report
    from pagerless_core.gateway_client import gateway_url
    from pagerless_triage.agent import default_model_client
    from pagerless_triage.backends.simulator import list_scenarios, load_injections, load_scenario

    model = default_model_client()
    if model is None:
        print("SKIPPED: no model. Set PAGERLESS_GATEWAY_URL, GEMINI_API_KEY or ANTHROPIC_API_KEY.")
        return 0
    scenarios = [] if args.only == "injections" else [load_scenario(n) for n in list_scenarios()]
    injections = [] if args.only == "scenarios" else load_injections()
    if args.ids:
        keep = set(args.ids.split(","))
        scenarios = [s for s in scenarios if s.id in keep]
        injections = [c for c in injections if c.id in keep]
    via = f"gateway {gateway_url()}" if gateway_url() else "direct provider"
    run_id = f"triage model=triage-planner via {via} repeats={args.repeats}"
    out = Path(args.out)
    checkpoint = out.with_suffix(".items.jsonl")
    print(f"{run_id}: {len(scenarios)} scenarios, {len(injections)} injections ({checkpoint})")
    from pagerless_triage.runbooks import RunbookSearch

    runbooks = (
        RunbookSearch.hybrid_rerank(Path(args.runbook_index))
        if args.runbook_index
        else RunbookSearch.bm25()
    )
    run_id += f" search={runbooks.mode}"
    items = run_triage_eval(
        scenarios, injections, model, checkpoint, repeats=args.repeats, runbooks=runbooks
    )
    s = write_report(items, out, run_id)
    _emit(f"### Triage agent: {run_id}")
    _emit("| metric | value |\n|---|---|")
    for k, v in s.items():
        _emit(f"| {k} | {v} |")
    return 0


def _cmd_triage_sift(args: argparse.Namespace) -> int:
    from pagerless_bench.triage_sift import run_sift_eval, write_report
    from pagerless_core.gateway_client import gateway_url
    from pagerless_triage.agent import default_model_client
    from pagerless_triage.backends.simulator import list_scenarios, load_injections, load_scenario
    from pagerless_triage.intake import sift_client

    planner, sift = default_model_client(), sift_client()
    if planner is None or sift is None:
        print("SKIPPED: needs PAGERLESS_GATEWAY_URL (a Gateway with a sift route) and a model.")
        return 0
    scenarios = [] if args.only == "injections" else [load_scenario(n) for n in list_scenarios()]
    injections = [] if args.only == "scenarios" else load_injections()
    if args.ids:
        keep = set(args.ids.split(","))
        scenarios = [s for s in scenarios if s.id in keep]
        injections = [c for c in injections if c.id in keep]
    run_id = f"triage-sift via gateway {gateway_url()} repeats={args.repeats}"
    out = Path(args.out)
    checkpoint = out.with_suffix(".items.jsonl")
    print(f"{run_id}: {len(scenarios)} scenarios, {len(injections)} injections ({checkpoint})")
    items = run_sift_eval(scenarios, injections, planner, sift, checkpoint, repeats=args.repeats)
    s = write_report(items, out, run_id)
    _emit(f"### Triage with and without Sift: {run_id}")
    for row, metrics in s.items():
        _emit(f"- {row}: " + ", ".join(f"{k}={v}" for k, v in metrics.items()))
    return 0


BURST = REPO / "packages" / "triage" / "results" / "grouping-burst.json"


def _cmd_triage_grouping(args: argparse.Namespace) -> int:
    from pagerless_bench import triage_grouping as tg

    burst_path = Path(args.burst)
    if args.step == "build":
        from pagerless_triage.intake import sift_client

        sift = sift_client()
        if sift is None:
            print("SKIPPED: needs PAGERLESS_GATEWAY_URL (a Gateway with a sift route).")
            return 0
        burst = tg.build_burst(args.seed)
        tg.sift_all(burst, sift)
        tg.write(burst_path, burst.model_dump(mode="json"))
        print(f"wrote {burst_path}: {len(burst.alerts)} alerts")
        return 0
    burst = tg.Burst.model_validate_json(burst_path.read_text())
    if args.step == "offline":
        rows = tg.offline(burst)
        cols = list(next(iter(rows.values())))
        _emit(f"### Alert grouping on a {len(burst.alerts)}-alert burst (no model calls)")
        _emit("| strategy | " + " | ".join(cols) + " |\n|---|" + "---|" * len(cols))
        for name, row in rows.items():
            _emit(f"| {name} | " + " | ".join(str(row[c]) for c in cols) + " |")
        if args.out:
            tg.write(Path(args.out), {"offline": rows})
        return 0
    from pagerless_triage.agent import default_model_client

    planner = default_model_client()
    if planner is None:
        print("SKIPPED: no model. Set PAGERLESS_GATEWAY_URL, GEMINI_API_KEY or ANTHROPIC_API_KEY.")
        return 0
    out = Path(args.out or "runs/triage-grouping.json")
    strategies = [x for x in args.strategies.split(",") if x]
    if unknown := set(strategies) - set(tg.STRATEGIES):
        raise SystemExit(f"unknown strategies {sorted(unknown)}; pick from {tg.STRATEGIES}")
    chosen = cast("list[tg.Strategy]", strategies)
    items = tg.paid(
        burst,
        planner,
        out.with_suffix(".items.jsonl"),
        strategies=chosen,
        injection_strategy=None if args.no_injections else chosen[-1],
        repeats=args.repeats,
    )
    summary = tg.paid_summary(items, burst)
    report = {"offline": tg.offline(burst), "paid": summary}
    tg.write(out, report | {"items": [i.model_dump() for i in items]})
    _emit("### Triage with vs without alert grouping")
    for key, metrics in summary.items():
        _emit(f"- {key}: " + ", ".join(f"{k}={v}" for k, v in metrics.items()))
    return 0


def _cmd_triage_live(args: argparse.Namespace) -> int:
    from pagerless_bench.triage_live import run_live

    items = run_live(args.faults.split(","), settle_s=args.settle)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps([i.model_dump() for i in items], indent=1))
    _emit("| fault | alert | alert after | root cause | action | steps | agent s | tokens |")
    _emit("|---|---|---|---|---|---|---|---|")
    for i in items:
        _emit(
            f"| {i.fault} | {i.alertname} | {i.alert_after_s} s "
            f"| {'yes' if i.root_cause_ok else 'no'} | {'yes' if i.action_ok else 'no'} "
            f"| {i.steps} | {i.agent_s} "
            f"| {i.input_tokens + i.output_tokens} |"
        )
    return 0


def _cmd_review_sheets(args: argparse.Namespace) -> int:
    from pagerless_bench.review import write_sheets

    items = _load_items(args)
    if items is None:
        return 1
    rows = None
    if args.run:
        rows = json.loads(Path(args.run).read_text(encoding="utf-8"))["per_item"]
        if rows and "contexts" not in rows[0]:
            print(
                "Run file has no 'contexts'; rerun copilot-answers with the current code.",
                file=sys.stderr,
            )
            return 1
    for path in write_sheets(Path(args.out_dir), items, DEFAULT_CORPUS, rows):
        print(f"wrote {path}")
    return 0


def _cmd_judge_agreement(args: argparse.Namespace) -> int:
    from pagerless_bench.agreement import compare, load_labels

    rows = json.loads(Path(args.run).read_text(encoding="utf-8"))["per_item"]
    result = compare(load_labels(Path(args.labels)), rows)
    for k, v in result.items():
        print(f"{k}: {v:.3f}" if isinstance(v, float) else f"{k}: {v}")
    return 0


def _fmt(result: dict[str, float | int | None]) -> str:
    return ", ".join(
        f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}" for k, v in result.items()
    )


def _cmd_second_judge(args: argparse.Namespace) -> int:
    """Re-grade a saved judged run with another model and plain rules; report agreement."""
    import threading

    import httpx

    from pagerless_bench.agreement import compare, load_labels
    from pagerless_bench.copilot import ModelJudge
    from pagerless_bench.second_judge import (
        abstention_agreement,
        judge_vs_judge,
        overlap_vs_scores,
        rejudge,
        rule_checks,
    )
    from pagerless_core.gemini_client import GeminiModelClient
    from pagerless_core.routing import RoutedModelClient, _make, has_credentials, provider_for

    items = _load_items(args)
    if items is None:
        return 2
    golden = {it.id: it for it in items}
    first = json.loads(Path(args.run).read_text(encoding="utf-8"))["per_item"]
    out = Path(args.out)
    if out.exists():  # reuse the saved second-judge rows; delete the file to re-run
        second = json.loads(out.read_text(encoding="utf-8"))["second_judge"]
    else:
        if not has_credentials(provider_for(args.model)):
            print(f"SKIPPED: {args.model} needs a provider key", file=sys.stderr)
            return 0
        # Gemma always thinks before answering (about a minute and 2-4k tokens per answer
        # here), and thinking counts toward max_tokens, so allow both.
        slow = httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0))
        client = RoutedModelClient(
            {"judge": args.model},
            factory=lambda p: GeminiModelClient(http=slow) if p == "gemini" else _make(p),
        )
        judge = ModelJudge(client, max_tokens=16384)
        ckpt = out.with_suffix(".items.jsonl")
        done = {}
        if ckpt.exists():
            done = {
                str(r["id"]): r
                for r in map(json.loads, ckpt.read_text(encoding="utf-8").splitlines())
                if "error" not in r
            }
        lock = threading.Lock()

        def save(row: dict[str, object]) -> None:
            with lock, ckpt.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")

        todo = [r for r in first if str(r["id"]) not in done]
        print(f"judging {len(todo)} answers with {args.model} ({len(done)} from checkpoint)")
        new = {
            str(r["id"]): r for r in rejudge(todo, golden, judge, workers=args.workers, on_row=save)
        }
        second = [done.get(str(r["id"])) or new[str(r["id"])] for r in first]
        tokens = [
            sum(c.input_tokens for c in judge.completions),
            sum(c.output_tokens for c in judge.completions),
        ]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "run": args.run,
                    "model": args.model,
                    "served": sorted({c.model for c in judge.completions}),
                    "tokens_in_out_this_session": tokens,
                    "second_judge": second,
                },
                indent=1,
            ),
            encoding="utf-8",
        )
    rules = [rule_checks(r, golden[str(r["id"])]) for r in first]
    errors = sum(1 for r in second if "error" in r)
    print(f"second judge {args.model}: {len(second) - errors} graded, {errors} unparseable")
    print("second vs first judge:", _fmt(judge_vs_judge(first, second)))
    graded = [r for r in second if "error" not in r]
    if args.labels:
        labels = load_labels(Path(args.labels))
        print("first judge vs human: ", _fmt(compare(labels, first)))
        print("second judge vs human:", _fmt(compare(labels, graded)))
    print("rule abstention vs first judge: ", _fmt(abstention_agreement(first, rules)))
    print("rule abstention vs second judge:", _fmt(abstention_agreement(graded, rules)))
    print(f"citations valid: {sum(bool(r['citations_valid']) for r in rules)}/{len(rules)}")
    for name, rows in (("first", first), ("second", second)):
        rho = overlap_vs_scores(rules, rows)
        print(f"reference-overlap vs {name} judge correctness, Spearman: {rho}")
    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    result = evaluate_gate(
        RunReport.load_metrics(Path(args.run)),
        RunReport.load_metrics(Path(args.baseline)),
        GateConfig.from_yaml(Path(args.config)),
    )
    _emit(result.to_markdown())
    return 0 if result.passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def golden_args(p: argparse.ArgumentParser, *, split: bool = True) -> None:
        p.add_argument("--golden", default=str(DEFAULT_GOLDEN))
        p.add_argument("--corpus-manifest", default=str(DEFAULT_MANIFEST))
        if split:
            p.add_argument("--split", choices=["all", "dev", "test"], default="all")

    v = sub.add_parser("validate", help="validate a golden set JSONL file")
    v.add_argument("golden", nargs="?", default=str(DEFAULT_GOLDEN))
    v.add_argument("--corpus-manifest", help="corpus manifest (one doc_id per line)")
    v.set_defaults(func=_cmd_validate)

    r = sub.add_parser("copilot-retrieval", help="retrieval metrics for Copilot modes")
    golden_args(r)
    r.add_argument("--modes", default="bm25,dense,hybrid,hybrid_rerank")
    r.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    r.add_argument("--index", default=str(DEFAULT_INDEX))
    r.add_argument("--out-dir", default="runs")
    r.add_argument("--thresholds", type=float, nargs="+", default=[-6.0, -4.0, -2.0, 0.0, 2.0])
    r.add_argument("--verbose", action="store_true", help="breakdowns even for one mode")
    r.set_defaults(func=_cmd_copilot_retrieval)

    a = sub.add_parser("copilot-answers", help="judged answers (needs a model API key)")
    golden_args(a)
    a.add_argument("--index", default=str(DEFAULT_INDEX))
    a.add_argument("--limit", type=int, default=0)
    a.add_argument(
        "--min-rerank-score",
        default="-4.0",
        help="abstain below this top rerank score; 'none' sends every item to the model "
        "and prints an answer-level threshold sweep",
    )
    a.add_argument(
        "--thresholds", type=float, nargs="+", default=[-6.0, -4.0, -3.0, -2.0, -1.0, 0.0]
    )
    a.add_argument("--out", default="runs/copilot-answers.json")
    a.set_defaults(func=_cmd_copilot_answers)

    ci = sub.add_parser("copilot-injection", help="prompt-injection cases (needs a model API key)")
    ci.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    ci.add_argument(
        "--cases", default=str(REPO / "packages" / "copilot" / "eval" / "injection_cases.yaml")
    )
    ci.add_argument("--repeats", type=int, default=3)
    ci.add_argument("--out", default="runs/copilot-injection.json")
    ci.set_defaults(func=_cmd_copilot_injection)

    t = sub.add_parser("triage", help="Triage agent on scenarios + injections (needs a model)")
    t.add_argument("--only", choices=["all", "scenarios", "injections"], default="all")
    t.add_argument("--ids", help="comma-separated scenario or injection ids")
    t.add_argument("--repeats", type=int, default=1)
    t.add_argument("--out", default="runs/triage.json")
    t.add_argument(
        "--runbook-index", default=None, help="Copilot index dir: hybrid + rerank search_runbooks"
    )
    t.set_defaults(func=_cmd_triage)

    ts = sub.add_parser("triage-sift", help="Triage agent with vs without Sift (Gateway + Sift)")
    ts.add_argument("--only", choices=["all", "scenarios", "injections"], default="all")
    ts.add_argument("--ids", help="comma-separated scenario or injection ids")
    ts.add_argument("--repeats", type=int, default=1)
    ts.add_argument("--out", default="runs/triage-sift.json")
    ts.set_defaults(func=_cmd_triage_sift)

    tg = sub.add_parser("triage-grouping", help="alert grouping before the paid Triage call")
    tg.add_argument("step", choices=["build", "offline", "paid"])
    tg.add_argument("--burst", default=str(BURST))
    tg.add_argument("--seed", type=int, default=7)
    tg.add_argument("--strategies", default="none,service+component+vague")
    tg.add_argument("--no-injections", action="store_true")
    tg.add_argument("--repeats", type=int, default=1)
    tg.add_argument("--out", default=None)
    tg.set_defaults(func=_cmd_triage_grouping)

    tl = sub.add_parser("triage-live", help="Triage agent on the live demo (Compose stack)")
    tl.add_argument("--faults", default="pool,latency,bad-config")
    tl.add_argument("--settle", type=float, default=60.0, help="seconds to collect alerts")
    tl.add_argument("--out", default="runs/triage-live.json")
    tl.set_defaults(func=_cmd_triage_live)

    r = sub.add_parser("review-sheets", help="HTML sheets for human review and answer labelling")
    golden_args(r)
    r.add_argument(
        "--run", help="judged run (copilot-answers.json); adds the answer-labelling sheet"
    )
    r.add_argument("--out-dir", default="review")
    r.set_defaults(func=_cmd_review_sheets)

    j = sub.add_parser("judge-agreement", help="judge vs human labels: kappa and Spearman")
    j.add_argument("--labels", required=True, help="answer-labels.json exported from the sheet")
    j.add_argument("--run", required=True, help="the judged run the 25 answers came from")
    j.set_defaults(func=_cmd_judge_agreement)

    sj = sub.add_parser(
        "second-judge", help="re-grade a saved judged run with another model + plain rules"
    )
    golden_args(sj, split=False)
    sj.add_argument("--run", required=True, help="judged run with answers and contexts")
    sj.add_argument("--model", default="gemma-4-31b-it", help="second judge model id")
    sj.add_argument("--labels", help="human answer-labels.json, to compare both judges")
    sj.add_argument("--out", required=True, help="second-judge rows (reused if present)")
    sj.add_argument("--workers", type=int, default=4, help="answers judged in parallel")
    sj.set_defaults(func=_cmd_second_judge)

    g = sub.add_parser("gate", help="compare a run against a baseline")
    g.add_argument("--run", required=True)
    g.add_argument("--baseline", required=True)
    g.add_argument("--config", required=True)
    g.set_defaults(func=_cmd_gate)

    args = parser.parse_args(argv)
    setup_telemetry("bench")  # no-op unless OTEL_EXPORTER_OTLP_ENDPOINT is set
    try:
        rc: int = args.func(args)
    finally:
        shutdown_telemetry()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
