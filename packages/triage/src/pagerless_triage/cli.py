"""``pagerless-triage``: run the MCP server or the alerts webhook.

pagerless-triage scenarios                                   # list scenario names
pagerless-triage mcp --scenario checkout-pool-exhaustion     # stdio, simulator backend
pagerless-triage mcp --live                                  # stdio, Docker Compose demo
pagerless-triage webhook --port 8080                         # POST /alerts
pagerless-triage investigate --scenario checkout-pool-exhaustion   # agent + approval prompt
pagerless-triage investigate --live --alert deploy/demo/alerts/checkout-pool-exhausted.json
pagerless-triage webhook --agent --actions-dsn postgresql://...  # approved actions run for real
pagerless-triage worker --dsn postgresql://... --service checkout=http://localhost:8000
pagerless-triage actions list --dsn postgresql://...            # or: actions show <run id>
pagerless-triage chaos --trials 100 --out packages/triage/results/chaos.json
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pagerless_triage.backends.base import Backend

if TYPE_CHECKING:
    from pagerless_triage.agent import LangGraphTriageAgent
    from pagerless_triage.agent_types import ActionProposal, TriageResult


def _backend(args: argparse.Namespace) -> Backend:
    if args.live:
        from pagerless_triage.backends.live import LiveBackend

        live = LiveBackend(args.prometheus_url, {"checkout": args.checkout_url})
        if namespace := os.environ.get("PAGERLESS_KUBE_NAMESPACE"):
            # Inside the kind cluster: pods, logs and events come from the Kubernetes API.
            from pagerless_triage.backends.kubernetes import KubeAPI, KubernetesBackend

            return KubernetesBackend(live, namespace, KubeAPI.in_cluster())
        return live
    from pagerless_triage.backends.simulator import SimulatorBackend, load_scenario

    return SimulatorBackend(load_scenario(args.scenario))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pagerless-triage", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scenarios", help="list the simulator's scenarios")

    m = sub.add_parser("mcp", help="run the MCP server")
    src = m.add_mutually_exclusive_group(required=True)
    src.add_argument("--scenario", help="scenario name or path (simulator backend)")
    src.add_argument("--live", action="store_true", help="read the Docker Compose demo")
    m.add_argument(
        "--prometheus-url", default=os.environ.get("PROMETHEUS_URL", "http://localhost:9090")
    )
    m.add_argument(
        "--checkout-url", default=os.environ.get("CHECKOUT_URL", "http://localhost:8000")
    )
    m.add_argument(
        "--runbook-index",
        type=Path,
        help="Copilot index dir for hybrid + rerank search (needs model deps); default BM25",
    )
    m.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    m.add_argument("--port", type=int, default=8090, help="for streamable-http")

    i = sub.add_parser("investigate", help="run the agent on one incident, then ask to approve")
    src = i.add_mutually_exclusive_group(required=True)
    src.add_argument("--scenario", help="scenario name or path (simulator backend)")
    src.add_argument("--injection", help="prompt-injection case id (simulator backend)")
    src.add_argument("--live", action="store_true", help="read the Docker Compose demo")
    i.add_argument("--alert", type=Path, help="Alertmanager payload JSON (needed with --live)")
    i.add_argument(
        "--prometheus-url", default=os.environ.get("PROMETHEUS_URL", "http://localhost:9090")
    )
    i.add_argument(
        "--checkout-url", default=os.environ.get("CHECKOUT_URL", "http://localhost:8000")
    )
    i.add_argument("--approve", choices=["ask", "all", "none"], default="ask")
    i.add_argument("--json", action="store_true", help="print the full result as JSON")

    w = sub.add_parser("webhook", help="run the alerts webhook (POST /alerts)")
    w.add_argument("--host", default="0.0.0.0")
    w.add_argument("--port", type=int, default=8080)
    w.add_argument("--record-dir", type=Path, help="save every received payload here as JSON")
    w.add_argument(
        "--agent",
        action="store_true",
        default=bool(os.environ.get("PAGERLESS_TRIAGE_AGENT")),
        help="run the Triage agent on each firing alert against the live demo (needs a model); "
        "default from PAGERLESS_TRIAGE_AGENT",
    )
    w.add_argument(
        "--sift",
        action="store_true",
        default=bool(os.environ.get("PAGERLESS_SIFT")),
        help="turn each alert into an Incident with Sift via the Gateway's sift route (needs "
        "PAGERLESS_GATEWAY_URL); on failure the raw alert is used. Default from PAGERLESS_SIFT",
    )
    w.add_argument(
        "--group",
        action="store_true",
        default=bool(os.environ.get("PAGERLESS_GROUP")),
        help="group alerts by service and Sift's suspected component before the agent: one "
        "run per group, info alerts and re-sends skipped. Default from PAGERLESS_GROUP",
    )
    w.add_argument(
        "--group-wait",
        type=float,
        default=float(os.environ.get("PAGERLESS_GROUP_WAIT_S", "30")),
        help="seconds a new group waits for more alerts before its run starts",
    )
    w.add_argument(
        "--prometheus-url", default=os.environ.get("PROMETHEUS_URL", "http://localhost:9090")
    )
    w.add_argument(
        "--checkout-url", default=os.environ.get("CHECKOUT_URL", "http://localhost:8000")
    )

    w.add_argument(
        "--actions-dsn",
        default=os.environ.get("PAGERLESS_ACTIONS_DSN"),
        help="Postgres DSN: queue approved actions as durable runs for workers instead of "
        "simulating them. Default from PAGERLESS_ACTIONS_DSN",
    )

    k = sub.add_parser("worker", help="execute approved actions from Postgres (durable sagas)")
    k.add_argument("--dsn", default=os.environ.get("PAGERLESS_ACTIONS_DSN"), required=False)
    k.add_argument("--schema", default="pagerless_actions")
    k.add_argument(
        "--service",
        action="append",
        default=[],
        metavar="NAME=URL",
        help="a service's admin API base URL (repeatable); default checkout=$CHECKOUT_URL",
    )
    k.add_argument("--lease-s", type=float, default=5.0, help="lease length; renewed every 1/3")
    k.add_argument("--poll-s", type=float, default=0.5, help="idle wait between claims")
    k.add_argument(
        "--no-idempotency-keys",
        action="store_true",
        help="send mutations without keys (unsafe; the chaos test's baseline)",
    )
    k.add_argument(
        "--crash-at",
        help="testing: exit like kill -9 at POINT[:STEP], POINT one of "
        "before_call, after_call, after_record, before_undo, after_undo",
    )

    a = sub.add_parser("actions", help="list or show durable action runs")
    a.add_argument("what", choices=["list", "show"])
    a.add_argument("run_id", nargs="?")
    a.add_argument("--dsn", default=os.environ.get("PAGERLESS_ACTIONS_DSN"))
    a.add_argument("--schema", default="pagerless_actions")

    c = sub.add_parser("chaos", help="kill workers mid-action; count duplicate side effects")
    c.add_argument("--trials", type=int, default=100, help="random kill -9 trials (keys on)")
    c.add_argument("--control-trials", type=int, default=50, help="same, keys off")
    c.add_argument("--zombie-trials", type=int, default=20, help="kill -STOP / -CONT trials")
    c.add_argument("--lease-s", type=float, default=2.0)
    c.add_argument("--admin-delay-ms", type=int, default=250)
    c.add_argument("--dsn", help="existing Postgres; default a throwaway local cluster")
    c.add_argument("--out", type=Path, help="write the results JSON here")
    c.add_argument("--logs", type=Path, default=Path("runs/chaos-logs"))
    c.add_argument("--seed", type=int, default=7)

    args = parser.parse_args(argv)
    if args.cmd == "scenarios":
        from pagerless_triage.backends.simulator import list_scenarios

        print("\n".join(list_scenarios()))
    elif args.cmd == "mcp":
        from pagerless_triage.runbooks import RunbookSearch
        from pagerless_triage.server import build_server

        runbooks = (
            RunbookSearch.hybrid_rerank(args.runbook_index)
            if args.runbook_index
            else RunbookSearch.bm25()
        )
        server = build_server(_backend(args), runbooks)
        if args.transport == "stdio":
            server.run("stdio")
        else:
            server.run("streamable-http", port=args.port)
    elif args.cmd == "investigate":
        return _investigate(args)
    elif args.cmd == "worker":
        return _worker(args)
    elif args.cmd == "actions":
        return _actions(args)
    elif args.cmd == "chaos":
        from pagerless_triage.execution import chaos

        return chaos.main(
            trials=args.trials,
            control_trials=args.control_trials,
            zombie_trials=args.zombie_trials,
            lease_s=args.lease_s,
            admin_delay_ms=args.admin_delay_ms,
            dsn=args.dsn,
            out=args.out,
            seed=args.seed,
            logs=args.logs,
        )
    else:
        import logging

        import uvicorn

        from pagerless_core.tracing import setup_telemetry
        from pagerless_triage.webhook import create_app

        logging.basicConfig(level=logging.INFO)
        if args.record_dir:
            args.record_dir.mkdir(parents=True, exist_ok=True)
        agent = None
        if args.agent:
            args.live = True
            agent = _agent(args, _backend(args))
            setup_telemetry("pagerless-triage")
        sift = None
        if args.sift:
            from pagerless_triage.intake import sift_client

            sift = sift_client()
            if sift is None:
                raise SystemExit(
                    "--sift needs PAGERLESS_GATEWAY_URL (Sift is served by the Gateway)"
                )
        grouper = None
        if args.group:
            from pagerless_triage.grouping import AlertGrouper

            grouper = AlertGrouper(attach_vague=True)

        async def serve() -> None:
            # The action store's connection belongs to this event loop, so open it here.
            store = None
            if args.actions_dsn:
                from pagerless_triage.execution import ActionQueue
                from pagerless_triage.execution.store import ActionStore

                store = await ActionStore.connect(args.actions_dsn)
                await store.migrate()
                if agent is not None:
                    agent.use_actions(ActionQueue(store))
            app = create_app(
                record_dir=args.record_dir,
                agent=agent,
                sift=sift,
                grouper=grouper,
                group_wait_s=args.group_wait,
                actions=store,
            )
            await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port)).serve()

        import asyncio

        asyncio.run(serve())
    return 0


def _services(specs: Sequence[str]) -> dict[str, str]:
    out = {}
    for spec in specs or [f"checkout={os.environ.get('CHECKOUT_URL', 'http://localhost:8000')}"]:
        name, sep, url = spec.partition("=")
        if not sep or not name or not url:
            raise SystemExit(f"--service wants NAME=URL, got {spec!r}")
        out[name] = url
    return out


def _worker(args: argparse.Namespace) -> int:
    import asyncio
    import logging
    import signal

    from pagerless_triage.execution.ops import Target
    from pagerless_triage.execution.store import ActionStore
    from pagerless_triage.execution.worker import Worker, crash_hook_from_spec

    if not args.dsn:
        raise SystemExit("worker needs --dsn or PAGERLESS_ACTIONS_DSN")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    async def run() -> None:
        store = await ActionStore.connect(args.dsn, args.schema)
        await store.migrate()
        target = Target(_services(args.service), send_keys=not args.no_idempotency_keys)
        crash = crash_hook_from_spec(args.crash_at) if args.crash_at else None
        worker = Worker(store, target, lease_s=args.lease_s, crash=crash)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        try:
            await worker.run_forever(stop, poll_s=args.poll_s)
        finally:
            await target.aclose()
            await store.close()
            logging.getLogger("pagerless_triage.worker").info("stopped: %s", worker.stats)

    asyncio.run(run())
    return 0


def _actions(args: argparse.Namespace) -> int:
    import asyncio
    import json

    from pagerless_triage.execution.store import ActionStore

    if not args.dsn:
        raise SystemExit("actions needs --dsn or PAGERLESS_ACTIONS_DSN")

    async def run() -> int:
        store = await ActionStore.connect(args.dsn, args.schema)
        try:
            if args.what == "list":
                for r in await store.list_runs():
                    done = sum(s.status == "done" for s in r.steps)
                    print(
                        f"{r.id}  {r.status:12} {r.plan.action.value:22} {r.plan.target:28} "
                        f"steps {done}/{len(r.steps)}  claims {r.claims}"
                    )
                return 0
            run = await store.get(args.run_id or "")
            if run is None:
                print(f"no run {args.run_id!r}", file=sys.stderr)
                return 1
            print(json.dumps(run.model_dump(mode="json"), indent=2))
            for e in await store.events(run.id):
                print(
                    e["ts"].isoformat(timespec="milliseconds"),
                    e["worker"],
                    e["event"],
                    json.dumps(e["detail"]),
                )
            return 0
        finally:
            await store.close()

    return asyncio.run(run())


def _agent(args: argparse.Namespace, backend: Backend) -> LangGraphTriageAgent:
    from mcp import Client

    from pagerless_triage.agent import LangGraphTriageAgent, default_model_client
    from pagerless_triage.runbooks import RunbookSearch
    from pagerless_triage.server import build_server

    model = default_model_client()
    if model is None:
        raise SystemExit("no model: set PAGERLESS_GATEWAY_URL, GEMINI_API_KEY or ANTHROPIC_API_KEY")
    server = build_server(backend, RunbookSearch.bm25())
    return LangGraphTriageAgent(model, lambda: Client(server), backend.services)


def _investigate(args: argparse.Namespace) -> int:
    import asyncio
    import json

    from pagerless_core.tracing import setup_telemetry, shutdown_telemetry, tracer
    from pagerless_triage.agent import Pending
    from pagerless_triage.backends.simulator import SimulatorBackend, load_injections
    from pagerless_triage.webhook import AlertmanagerPayload, incident_from_alert

    if args.injection:
        case = {c.id: c for c in load_injections()}[args.injection]
        scenario = case.scenario()
        backend: Backend = SimulatorBackend(scenario)
        incident = scenario.incident
    elif args.live:
        if args.alert is None:
            raise SystemExit("--live needs --alert <Alertmanager payload JSON>")
        payload = AlertmanagerPayload.model_validate_json(args.alert.read_text())
        incident = incident_from_alert(payload.alerts[0])
        backend = _backend(args)
    else:
        from pagerless_triage.backends.simulator import load_scenario

        scenario = load_scenario(args.scenario)
        backend = SimulatorBackend(scenario)
        incident = scenario.incident

    setup_telemetry("pagerless-triage")
    investigation = _agent(args, backend).investigation(incident)

    async def run() -> TriageResult:
        with tracer().start_as_current_span("triage.cli") as root:
            trace_id = format(root.get_span_context().trace_id, "032x")
            first = await investigation.start()
            if isinstance(first, Pending):
                answers = _ask(first.proposals, args.approve)
                result = await investigation.resume(answers)
            else:
                result = first
        print(f"trace id: {trace_id}", file=sys.stderr)
        return result

    try:
        result = asyncio.run(run())
    finally:
        shutdown_telemetry()
    if args.json:
        print(json.dumps(result.model_dump(mode="json"), indent=1))
        return 0
    d = result.diagnosis
    print(f"\nRoot cause ({d.confidence:.0%}): {d.root_cause}")
    for e in d.evidence:
        print(f"  - {e}")
    print("  cites: " + (" ".join(c.render() for c in d.citations) or "none"))
    for dp in result.dropped:
        print(f"Dropped by guard: {dp.proposal.kind} {dp.proposal.target} ({dp.reason})")
    for dec in result.decisions:
        print(dec.simulated or f"Rejected: {dec.proposal.kind} {dec.proposal.target}")
    if result.injection_flags:
        print(f"Injection flags: {list(result.injection_flags)}")
    u = result.usage
    cost = f"${u.cost_usd:.4f}" if u.cost_usd is not None else "unknown $"
    print(
        f"{result.steps} steps, {result.tool_calls} tool calls ({result.wasted_calls} wasted), "
        f"{u.input_tokens}+{u.output_tokens} tokens, {cost}, {result.wall_ms / 1000:.1f} s, "
        f"stop: {result.stop_reason}"
    )
    return 0


def _ask(proposals: Sequence[ActionProposal], mode: str) -> list[bool]:
    """The approval prompt. Default answer is no."""
    answers = []
    for n, p in enumerate(proposals, 1):
        cites = " ".join(c.render() for c in p.citations)
        print(f"\nProposal {n}: {p.kind.value} {p.target}\n  why: {p.reason} {cites}")
        if mode == "ask":
            ok = input("  Approve (simulated only)? [y/N] ").strip().lower() in {"y", "yes"}
        else:
            ok = mode == "all"
            print(f"  {'approved' if ok else 'rejected'} (--approve {mode})")
        answers.append(ok)
    return answers


if __name__ == "__main__":
    sys.exit(main())
