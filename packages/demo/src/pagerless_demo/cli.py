"""``pagerless-demo``: run the checkout service, inject faults, replay recorded alerts.

pagerless-demo serve                      # the checkout API on :8000
pagerless-demo inject latency --ms 800    # or: pool, bad-config
pagerless-demo clear                      # remove every fault (rolls back bad-config)
pagerless-demo replay deploy/demo/alerts/checkout-pool-exhausted.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

from pagerless_demo.app import FAULTS

DEFAULT_SERVICE_URL = os.environ.get("PAGERLESS_DEMO_URL", "http://localhost:8000")
DEFAULT_ALERTS_URL = os.environ.get("PAGERLESS_ALERTS_URL", "http://localhost:8080/alerts")


def replay(path: Path, url: str, client: httpx.Client | None = None) -> httpx.Response:
    """POST a recorded Alertmanager webhook payload, exactly as Alertmanager would."""
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or "alerts" not in payload:
        raise ValueError(f"{path} is not an Alertmanager webhook payload (no 'alerts' key)")
    with client or httpx.Client(timeout=30) as c:
        return c.post(url, json=payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pagerless-demo", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="run the checkout service")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--traffic-rps", type=float, default=5.0, help="self-generated checkouts/s")
    p.add_argument(
        "--admin-delay-ms",
        type=int,
        default=0,
        help="time each /admin mutation takes before it applies (the chaos test widens it)",
    )
    p.add_argument(
        "--admin-fail-rate", type=float, default=0.0, help="share of mutations answering 503"
    )
    p.add_argument("--admin-fail-mode", choices=["before", "after"], default="after")

    p = sub.add_parser("inject", help="turn on a fault")
    p.add_argument("fault", choices=FAULTS)
    p.add_argument("--ms", type=int, default=800, help="extra latency for the latency fault")
    p.add_argument("--url", default=DEFAULT_SERVICE_URL)

    p = sub.add_parser("clear", help="turn off every fault")
    p.add_argument("--url", default=DEFAULT_SERVICE_URL)

    p = sub.add_parser("replay", help="POST a recorded alert to the Pagerless webhook")
    p.add_argument("alert", type=Path)
    p.add_argument("--url", default=DEFAULT_ALERTS_URL)

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        import uvicorn

        from pagerless_demo.app import Settings, create_app

        uvicorn.run(
            create_app(
                Settings(
                    stdout_logs=True,
                    traffic_rps=args.traffic_rps,
                    admin_delay_s=args.admin_delay_ms / 1000,
                    admin_fail_rate=args.admin_fail_rate,
                    admin_fail_mode=args.admin_fail_mode,
                )
            ),
            host=args.host,
            port=args.port,
            log_level="warning",
        )
        return 0
    if args.cmd == "inject":
        r = httpx.post(f"{args.url}/admin/faults/{args.fault}", params={"ms": args.ms})
    elif args.cmd == "clear":
        r = httpx.delete(f"{args.url}/admin/faults")
    else:
        r = replay(args.alert, args.url)
    print(r.status_code, r.text)
    return 0 if r.is_success else 1


if __name__ == "__main__":
    sys.exit(main())
