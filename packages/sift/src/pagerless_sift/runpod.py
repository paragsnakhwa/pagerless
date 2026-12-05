"""Drive one RunPod GPU pod for Sift: create it, watch it, fetch outputs, delete it.

The pod runs ``runpod/pod.sh`` from a pinned commit of this public repo, so it needs no
GitHub or Hugging Face token. Outputs come back over the pod's HTTPS proxy
(``https://<pod>-8000.proxy.runpod.net``), and vLLM serves on port 8001 for the benchmark.

Uses RunPod's GraphQL API (api.runpod.io) with ``RUNPOD_API_KEY``.

    python -m pagerless_sift.runpod price --gpu "NVIDIA GeForce RTX 4090"
    python -m pagerless_sift.runpod create --commit <sha> --gpu "NVIDIA GeForce RTX 4090"
    python -m pagerless_sift.runpod status <pod-id>
    python -m pagerless_sift.runpod fetch <pod-id> r8/train_log.jsonl --to runs/sift/r8/
    python -m pagerless_sift.runpod delete <pod-id>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

API = "https://api.runpod.io/graphql"
IMAGE = "runpod/pytorch:2.2.0-cu1290-torch280-ubuntu2404"
"""Ubuntu 24.04 (Python 3.12, which pagerless-core needs) with CUDA; pod.sh adds vLLM."""
POD_SCRIPT_URL = (
    "https://raw.githubusercontent.com/paragsnakhwa/pagerless/{commit}/packages/sift/runpod/pod.sh"
)


def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    key = os.environ.get("RUNPOD_API_KEY")
    if not key:
        raise SystemExit("set RUNPOD_API_KEY")
    with httpx.Client(timeout=60) as http:
        r = http.post(
            API,
            json={"query": query, "variables": variables or {}},
            headers={"authorization": f"Bearer {key}"},
        )
    if r.status_code != 200:
        raise SystemExit(f"RunPod API {r.status_code}: {r.text[:300]}")
    body: dict[str, Any] = r.json()
    if body.get("errors"):
        raise SystemExit(f"RunPod API error: {json.dumps(body['errors'])[:500]}")
    data: dict[str, Any] = body["data"]
    return data


def proxy_url(pod_id: str, port: int) -> str:
    return f"https://{pod_id}-{port}.proxy.runpod.net"


def pod_input(commit: str, gpu: str, cloud: str, ranks: str, epochs: str) -> dict[str, Any]:
    script = POD_SCRIPT_URL.format(commit=commit)
    return {
        "name": f"pagerless-sift-{commit[:7]}",
        "imageName": IMAGE,
        "gpuTypeId": gpu,
        "gpuCount": 1,
        "cloudType": cloud,
        "containerDiskInGb": 80,
        "volumeInGb": 0,
        "minVcpuCount": 4,
        "minMemoryInGb": 24,
        "ports": "8000/http,8001/http",
        "env": [
            {"key": "SIFT_COMMIT", "value": commit},
            {"key": "SIFT_RANKS", "value": ranks},
            {"key": "SIFT_EPOCHS", "value": epochs},
        ],
        "dockerArgs": f"bash -c 'curl -fsSL {script} -o /pod.sh && bash /pod.sh'",
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pagerless_sift.runpod")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--commit", required=True)
    c.add_argument("--gpu", default="NVIDIA GeForce RTX 4090")
    c.add_argument("--cloud", default="SECURE", choices=["SECURE", "COMMUNITY"])
    c.add_argument("--ranks", default="8 32")
    c.add_argument("--epochs", default="2")
    c.add_argument("--dry-run", action="store_true")
    for name in ("status", "delete"):
        sub.add_parser(name).add_argument("pod_id")
    f = sub.add_parser("fetch")
    f.add_argument("pod_id")
    f.add_argument("paths", nargs="+", help="paths under /workspace/out on the pod")
    f.add_argument("--to", type=Path, default=Path("runs/sift"))
    pr = sub.add_parser("price")
    pr.add_argument("--gpu", default="NVIDIA GeForce RTX 4090")
    args = p.parse_args(argv)

    if args.cmd == "price":
        q = """query($id: String) { myself { clientBalance } gpuTypes(input: {id: $id}) {
            id displayName memoryInGb securePrice communityPrice
            lowestPrice(input: {gpuCount: 1}) { uninterruptablePrice stockStatus } } }"""
        print(json.dumps(_gql(q, {"id": args.gpu}), indent=1))
        return 0
    if args.cmd == "create":
        spec = pod_input(args.commit, args.gpu, args.cloud, args.ranks, args.epochs)
        if args.dry_run:
            print(json.dumps(spec, indent=2))
            return 0
        q = """mutation($input: PodFindAndDeployOnDemandInput) {
            podFindAndDeployOnDemand(input: $input) { id costPerHr machine { gpuDisplayName } } }"""
        print(json.dumps(_gql(q, {"input": spec}), indent=1))
        return 0
    if args.cmd == "status":
        q = """query($id: String!) { pod(input: {podId: $id}) { id desiredStatus costPerHr
            runtime { uptimeInSeconds ports { privatePort isIpPublic } } } }"""
        print(json.dumps(_gql(q, {"id": args.pod_id}), indent=1))
        return 0
    if args.cmd == "delete":
        q = "mutation($id: String!) { podTerminate(input: {podId: $id}) }"
        print(json.dumps(_gql(q, {"id": args.pod_id})))
        return 0
    base = proxy_url(args.pod_id, 8000)
    with httpx.Client(timeout=600, follow_redirects=True) as http:
        for rel in args.paths:
            dest = args.to / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with http.stream("GET", f"{base}/{rel}") as r:
                if not r.is_success:
                    print(f"{rel}: HTTP {r.status_code}", file=sys.stderr)
                    continue
                with dest.open("wb") as fh:
                    for chunk in r.iter_bytes():
                        fh.write(chunk)
            print(f"{rel} -> {dest} ({dest.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
