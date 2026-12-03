"""``pagerless-triage``: run the MCP server or the alerts webhook.

pagerless-triage scenarios                                   # list scenario names
pagerless-triage mcp --scenario checkout-pool-exhaustion     # stdio, simulator backend
pagerless-triage mcp --live                                  # stdio, Docker Compose demo
pagerless-triage webhook --port 8080                         # POST /alerts
pagerless-triage investigate --scenario checkout-pool-exhaustion   # agent + approval prompt
pagerless-triage investigate --live --alert deploy/demo/alerts/checkout-pool-exhausted.json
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
        app = create_app(
            record_dir=args.record_dir,
            agent=agent,
            sift=sift,
            grouper=grouper,
            group_wait_s=args.group_wait,
        )
        uvicorn.run(app, host=args.host, port=args.port)
    return 0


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
