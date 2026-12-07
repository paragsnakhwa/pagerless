"""Load test for the Gateway on Kubernetes: does the HPA add replicas, and does latency recover?

Runs inside the cluster as a Job (``deploy/k8s/loadtest.sh`` starts it), so the load
generator talks to the Gateway Service directly instead of through ``kubectl port-forward``.

    python -m pagerless_gateway.cluster_loadtest --url http://gateway:8090 \
        --stages 30:4,240:48 --label hpa

``--stages`` is ``seconds:users`` steps: each user sends a request, waits for the answer and
sends the next (closed loop), like the other load tests. Every 5 s it also reads the Gateway
Deployment and its HPA from the Kubernetes API (read-only service account), so one JSON file
has the timeline: users, req/s, p50/p95 latency, errors, ready replicas, CPU %.
The Gateway's backend is the in-cluster model stub (``stub_server.py``), so the numbers
describe the Gateway and its scaling, not a model.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import random
import time
from pathlib import Path
from typing import Any

import httpx

from pagerless_gateway.loadtest import Req, Result, pct, send, summarize

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
WINDOW_S = 10.0
WORDS = (
    "postgres", "pool", "exhausted", "latency", "spike", "error", "budget", "runbook",
    "rollback", "deploy", "config", "timeout", "pod", "restart", "memory", "cpu", "queue",
    "backlog", "redis", "sidekiq", "replica", "lag", "disk",
)  # fmt: skip


def parse_stages(spec: str) -> list[tuple[float, int]]:
    """``"30:4,240:48"`` -> ``[(30.0, 4), (240.0, 48)]``."""
    out = []
    for part in spec.split(","):
        secs, users = part.split(":")
        out.append((float(secs), int(users)))
    return out


def users_at(stages: list[tuple[float, int]], t: float) -> int:
    """Active users at ``t`` seconds; 0 once the last stage ends."""
    end = 0.0
    for secs, users in stages:
        end += secs
        if t < end:
            return users
    return 0


def prompt(rng: random.Random) -> str:
    """A unique question each time, so nothing could be served from a cache."""
    return "On-call question: " + " ".join(rng.choices(WORDS, k=40)) + f" #{rng.random():.9f}"


class KubeWatcher:
    """Samples the Gateway Deployment and HPA every few seconds. GET only."""

    def __init__(self, deployment: str, hpa: str | None) -> None:
        self.deployment, self.hpa = deployment, hpa
        self.samples: list[dict[str, Any]] = []
        self.enabled = (SA_DIR / "token").exists()

    async def run(self, t0: float, stop: asyncio.Event) -> None:
        if not self.enabled:
            return
        ns = (SA_DIR / "namespace").read_text().strip()
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        base = f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
        async with httpx.AsyncClient(base_url=base, verify=str(SA_DIR / "ca.crt")) as http:
            while not stop.is_set():
                headers = {"Authorization": f"Bearer {(SA_DIR / 'token').read_text().strip()}"}
                row: dict[str, Any] = {"t": round(time.perf_counter() - t0, 1)}
                try:
                    d = await http.get(
                        f"/apis/apps/v1/namespaces/{ns}/deployments/{self.deployment}",
                        headers=headers,
                    )
                    st = d.json().get("status", {})
                    row["replicas"] = st.get("replicas", 0)
                    row["ready"] = st.get("readyReplicas", 0)
                    if self.hpa:
                        h = await http.get(
                            f"/apis/autoscaling/v2/namespaces/{ns}/horizontalpodautoscalers/"
                            f"{self.hpa}",
                            headers=headers,
                        )
                        hs = h.json().get("status", {})
                        row["desired"] = hs.get("desiredReplicas")
                        for m in hs.get("currentMetrics") or []:
                            cur = (m.get("resource") or {}).get("current") or {}
                            row["cpu_pct"] = cur.get("averageUtilization")
                except (httpx.HTTPError, ValueError) as e:
                    row["error"] = str(e)[:200]
                self.samples.append(row)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5)


def windows(
    results: list[Result], samples: list[dict[str, Any]], stages: list[tuple[float, int]]
) -> list[dict[str, Any]]:
    end = sum(s for s, _ in stages)
    rows = []
    t = 0.0
    while t < end:
        rs = [r for r in results if t <= r.t + r.latency_s < t + WINDOW_S]  # by finish time
        ok = [r.latency_s * 1000 for r in rs if r.status == 200]
        ks = [s for s in samples if t <= s["t"] < t + WINDOW_S and "ready" in s]
        last = ks[-1] if ks else {}
        rows.append(
            {
                "t": t,
                "users": users_at(stages, t),
                "rps": round(len(ok) / WINDOW_S, 1),
                "p50_ms": round(pct(ok, 0.5), 1) if ok else None,
                "p95_ms": round(pct(ok, 0.95), 1) if ok else None,
                "errors": sum(r.status != 200 for r in rs),
                "ready": last.get("ready"),
                "desired": last.get("desired"),
                "cpu_pct": last.get("cpu_pct"),
            }
        )
        t += WINDOW_S
    return rows


async def run(
    url: str,
    stages: list[tuple[float, int]],
    model: str,
    watcher: KubeWatcher,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    max_users = max(u for _, u in stages)
    total = sum(s for s, _ in stages)
    results: list[Result] = []
    rng = random.Random(0)
    stop = asyncio.Event()
    limits = httpx.Limits(max_connections=max_users + 10)
    client = httpx.AsyncClient(base_url=url, limits=limits, timeout=60, transport=transport)
    async with client as http:
        t0 = time.perf_counter()

        async def user(w: int) -> None:
            while (now := time.perf_counter() - t0) < total:
                if w >= users_at(stages, now):
                    await asyncio.sleep(0.2)
                    continue
                req = Req(client=f"user-{w % 4}", model=model, text=prompt(rng), max_tokens=64)
                try:
                    results.append(await send(http, req, t0))
                except httpx.HTTPError:
                    results.append(Result(t=now, latency_s=0.0, status=599, client=req.client))

        watch = asyncio.create_task(watcher.run(t0, stop))
        await asyncio.gather(*(user(w) for w in range(max_users)))
        stop.set()
        await watch

    # Steady state of the last stage: its second half, after any scaling has settled.
    last_s = stages[-1][0]
    steady = [r for r in results if r.t >= total - last_s / 2]
    return {
        "stages": [{"seconds": s, "users": u} for s, u in stages],
        "overall": summarize(results),
        "last_stage_second_half": {
            **summarize(steady),
            "rps": round(sum(r.status == 200 for r in steady) / (last_s / 2), 1),
        },
        "windows": windows(results, watcher.samples, stages),
        "kube_samples": watcher.samples,
    }


def main() -> None:  # pragma: no cover - runs in the cluster
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--url", default="http://gateway:8090")
    ap.add_argument("--stages", default="30:4,240:48")
    ap.add_argument("--model", default="loadtest", help="Gateway route that points at the stub")
    ap.add_argument("--label", default="run")
    ap.add_argument("--deployment", default="gateway")
    ap.add_argument("--hpa", default="gateway", help="HPA name; empty for none")
    args = ap.parse_args()
    watcher = KubeWatcher(args.deployment, args.hpa or None)
    out = asyncio.run(run(args.url, parse_stages(args.stages), args.model, watcher))
    out = {"label": args.label, **out}
    # One line, framed, so the wrapper script can cut it out of `kubectl logs`.
    print("RESULT " + json.dumps(out), flush=True)


if __name__ == "__main__":
    main()
