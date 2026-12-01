"""Drive one RunPod GPU pod for Sift: create it, watch it, fetch outputs, delete it.

The pod runs ``runpod/pod.sh`` from a pinned commit of this public repo, so it needs no
GitHub or Hugging Face token. Outputs come back over the pod's HTTPS proxy
(``https://<pod>-8000.proxy.runpod.net``), and vLLM serves on port 8001 for the benchmark.

Credentials: ``RUNPOD_API_KEY`` if set; otherwise the request goes out without one and the
environment's network secret for rest.runpod.io adds it.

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

API = "https://rest.runpod.io/v1"
IMAGE = "vllm/vllm-openai:v0.33.0"
POD_SCRIPT_URL = (
    "https://raw.githubusercontent.com/paragsnakhwa/pagerless/{commit}/packages/sift/runpod/pod.sh"
)


def _client() -> httpx.Client:
    headers = {"content-type": "application/json"}
    if key := os.environ.get("RUNPOD_API_KEY"):
        headers["authorization"] = f"Bearer {key}"
    return httpx.Client(base_url=API, headers=headers, timeout=60)


def proxy_url(pod_id: str, port: int) -> str:
    return f"https://{pod_id}-{port}.proxy.runpod.net"


def pod_spec(commit: str, gpu: str, cloud: str, ranks: str, epochs: str) -> dict[str, Any]:
    start = f"curl -fsSL {POD_SCRIPT_URL.format(commit=commit)} -o /pod.sh && bash /pod.sh"
    return {
        "name": f"pagerless-sift-{commit[:7]}",
        "imageName": IMAGE,
        "gpuTypeIds": [gpu],
        "gpuCount": 1,
        "cloudType": cloud,
        "containerDiskInGb": 80,
        "volumeInGb": 0,
        "ports": ["8000/http", "8001/http"],
        "env": {"SIFT_COMMIT": commit, "SIFT_RANKS": ranks, "SIFT_EPOCHS": epochs},
        "dockerEntrypoint": ["bash", "-c"],
        "dockerStartCmd": [start],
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
    args = p.parse_args(argv)

    if args.cmd == "create":
        spec = pod_spec(args.commit, args.gpu, args.cloud, args.ranks, args.epochs)
        if args.dry_run:
            print(json.dumps(spec, indent=2))
            return 0
        with _client() as http:
            r = http.post("/pods", json=spec)
        print(r.status_code, r.text[:2000])
        return 0 if r.is_success else 1
    if args.cmd == "status":
        with _client() as http:
            r = http.get(f"/pods/{args.pod_id}")
        print(r.status_code, r.text[:3000])
        return 0 if r.is_success else 1
    if args.cmd == "delete":
        with _client() as http:
            r = http.delete(f"/pods/{args.pod_id}")
        print(r.status_code, r.text[:500])
        return 0 if r.is_success else 1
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
