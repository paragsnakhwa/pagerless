"""``pagerless-triage``: run the MCP server or the alerts webhook.

pagerless-triage scenarios                                   # list scenario names
pagerless-triage mcp --scenario checkout-pool-exhaustion     # stdio, simulator backend
pagerless-triage mcp --live                                  # stdio, Docker Compose demo
pagerless-triage webhook --port 8080                         # POST /alerts
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from pagerless_triage.backends.base import Backend


def _backend(args: argparse.Namespace) -> Backend:
    if args.live:
        from pagerless_triage.backends.live import LiveBackend

        return LiveBackend(args.prometheus_url, {"checkout": args.checkout_url})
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

    w = sub.add_parser("webhook", help="run the alerts webhook (POST /alerts)")
    w.add_argument("--host", default="0.0.0.0")
    w.add_argument("--port", type=int, default=8080)
    w.add_argument("--record-dir", type=Path, help="save every received payload here as JSON")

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
    else:
        import logging

        import uvicorn

        from pagerless_triage.webhook import create_app

        logging.basicConfig(level=logging.INFO)
        if args.record_dir:
            args.record_dir.mkdir(parents=True, exist_ok=True)
        uvicorn.run(create_app(record_dir=args.record_dir), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
