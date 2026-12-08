# Pagerless on Kubernetes (kind + Helm)

The same services as the Docker Compose demo, running on a one-node Kubernetes cluster on a
laptop. What it adds: the Gateway **scales itself** with load (an HPA), every service has
**health checks and memory/CPU limits**, and Triage reads **real pod state, logs and events**
through the Kubernetes API with a permission set that can only read. Models stay outside the
cluster (Gemini over the API), so it fits an 8 GB Mac. Design and trade-offs:
[ADR 0012](../../docs/adr/0012-kubernetes-layer.md).

Plain-language glossary:
- **kind**: Kubernetes running inside one Docker container on your laptop.
- **Helm chart**: one folder of templates plus a `values.yaml`; `helm upgrade --install`
  turns it into everything the cluster needs. Ours: [`deploy/helm/pagerless`](../helm/pagerless).
- **Pod / Deployment / Service**: a running container / "keep N of these running" / one
  stable address in front of the pods.
- **HPA** (Horizontal Pod Autoscaler): adds or removes Gateway pods based on their CPU.
- **Readiness / liveness probe**: "should this pod get traffic?" / "should it be restarted?"
- **RBAC Role**: a list of what a service account may do. Triage's: read pods, logs and
  events in one namespace. Nothing else.

## What runs where

```mermaid
flowchart LR
  classDef ours fill:#dbeafe,stroke:#1d4ed8,color:#0b1b3f
  classDef infra fill:#f3f4f6,stroke:#6b7280,color:#111827
  classDef demo fill:#fef3c7,stroke:#b45309,color:#3b2405
  classDef outside fill:#fce7f3,stroke:#be185d,color:#3f0a24
  classDef k8s fill:#dcfce7,stroke:#15803d,color:#052e12

  subgraph SB["namespace pagerless-sandbox"]
    CO[/"checkout pod<br/>(fake service)"/]:::demo
  end
  subgraph PL["namespace pagerless"]
    PR[("Prometheus")]:::infra
    AM[("Alertmanager")]:::infra
    TR["Triage<br/>webhook + agent"]:::ours
    GW{{"Gateway x1-4<br/>HPA on CPU"}}:::ours
    RD[("Redis<br/>rate limits")]:::infra
    CP["Copilot<br/>keyword search"]:::ours
    OT[("OTel collector")]:::infra
    MS["model stub<br/>(load tests)"]:::ours
  end
  API[["Kubernetes API<br/>read-only Role"]]:::k8s
  GEM(["Gemini API<br/>outside the cluster"]):::outside

  CO -- "1 metrics" --> PR
  PR -- "2 alert fires" --> AM
  AM -- "3 POST /alerts" --> TR
  TR -- "4 pods, logs, events" --> API
  API -. "reads" .-> CO
  TR -- "5 plan step" --> GW
  CP -- "answer" --> GW
  GW -- "6 model call" --> GEM
  GW --- RD
  GW -. "route loadtest" .-> MS
  TR -. "spans" .-> OT
```

Blue: Pagerless code. Grey: off-the-shelf infrastructure. Yellow: the demo workload. Green:
Kubernetes itself. Pink: outside the cluster.

| Pod | Image | Memory in use (limit) | Probes |
|---|---|---|---|
| copilot | pagerless-copilot (BM25 only, no torch) | 151 MiB (320) | `/healthz` |
| triage | pagerless-triage | 187 MiB (384) | `/healthz` |
| gateway (1 to 4) | pagerless-gateway | 109 MiB each (192) | `/healthz`, 5 s `preStop` |
| model-stub | pagerless-gateway | 40 MiB (128) | `/healthz` |
| redis | redis:7.4-alpine | 3 MiB (64) | `redis-cli ping` |
| otel-collector | otel/opentelemetry-collector-contrib | 40 MiB (128) | `:13133` |
| prometheus / alertmanager | prom/* | 33 / 17 MiB (256 / 64) | `/-/ready` |
| checkout (sandbox) | pagerless-demo | 38 MiB (128) | ready `/healthz`, live: port |

About **1.1 GiB in use for the whole node** (Kubernetes itself ~0.45 GiB, Pagerless ~0.6
GiB), idle, measured with `kubectl top`. The Docker container for the node showed 1.8 GiB
including page cache.

## Run it on the Mac

```bash
brew install kind kubectl helm          # once
# Stop the Compose stack first: docker compose -f deploy/docker-compose.yml down
export GEMINI_API_KEY=...               # optional: without it routes use the stub and the agent is off
deploy/k8s/up.sh                        # cluster + images + metrics-server + chart, ~5 min the first time
deploy/k8s/check-rbac.sh                # what Triage's service account may do (14 checks)
```

The live demo, now on Kubernetes (three terminals):

```bash
kubectl -n pagerless port-forward svc/triage 8080:8080           # http://localhost:8080
kubectl -n pagerless-sandbox port-forward svc/checkout 8000:8000
uv run pagerless-demo inject pool        # alert reaches Triage in ~35 s; approve in the page
uv run pagerless-demo clear
```

Load test (about 12 minutes, writes `packages/gateway/results/k8s-hpa.json`):

```bash
deploy/k8s/loadtest.sh
kubectl -n pagerless get hpa gateway -w   # in another terminal, to watch it scale
```

Capacity with k6 (set the replicas first, e.g. `helm upgrade pagerless deploy/helm/pagerless -n pagerless --reset-then-reuse-values --set gateway.autoscaling.enabled=false --set gateway.replicas=4`):

```bash
deploy/k8s/capacity.sh fixed-4 200
```

Tear down: `kind delete cluster --name pagerless`.

## Results

Measured on a 4-CPU Linux cloud VM (kind v0.33, Kubernetes 1.37, one node), 2026-12-07.
Reproduce: `deploy/k8s/up.sh && deploy/k8s/check-rbac.sh && deploy/k8s/loadtest.sh`.

### Gateway capacity: does 4x the pods give 4x the throughput?

Yes, about 3.9x, once the load generator can send enough. Measured with k6 (a Go load
generator that used ~0.16 CPU), 200 virtual users, each sending a request as soon as the
last one is answered, to the Gateway's `loadtest` route. The backend is the in-cluster
model stub (always 0.3 s), so this measures the Gateway, not a model. Gateway pods: 250m
CPU requested, 500m limit. Reproduce: `deploy/k8s/capacity.sh <label> <users>`.

| Gateway setup (k6) | Users | req/s | p50 | p95 | Failed |
|---|---|---|---|---|---|
| 1 replica | 48 | 97 | 491 ms | 720 ms | 0 of 5,865 |
| 1 replica, overloaded | 200 | 73 | 2.9 s | 3.2 s | 192 of 4,477 (4%) |
| **4 replicas** | 200 | **387** | **493 ms** | **803 ms** | 28 of 23,436 (0.1%) |
| HPA 1 → 4, whole 4-minute run | 200 | 288 | 484 ms | 2.5 s | 454 of 69,246 (0.7%) |

- **The limit is each pod's CPU.** With 4 replicas every Gateway pod ran at 340 to 420m of
  its 500m limit; k6 used ~160m and the stub ~250m. One pod tops out near 100 req/s, so 4
  pods give ~390. Pushed past that, one pod gets *slower*, not just full (73 req/s, 4% of
  requests reset): that is why the HPA matters.
- **HPA run:** 1 replica for the first ~50 s (overloaded; most of the 454 failures and the
  2.5 s p95 are from then), 3 replicas for ~40 s, then 4 for the rest. The average
  includes that ramp; at 4 replicas it runs like the fixed-4 row.
- **The 28 resets with 4 replicas** (0.1%) are not explained yet; pods were near their CPU
  limit. Raw data: `packages/gateway/results/k8s-capacity-k6.json`.
- **Ceiling of this machine:** the node has 4 vCPUs shared by everything; 4 Gateway pods at
  500m plus the stub, k6 and Kubernetes itself already use most of it, so more replicas
  wouldn't add much here.

### Gateway scaling over time (HPA), 48 users

The first test, with the Python load generator (`loadtest.sh`), which also samples the
replica count every 5 s. Numbers are the second half of the 48-user stage.

| Setup | req/s | p50 | p95 | Errors | Replicas |
|---|---|---|---|---|---|
| 1 fixed replica | 104 | 450 ms | 673 ms | 0 | 1 |
| 4 fixed replicas | 154 | 308 ms | 324 ms | 0 | 4 |
| **HPA, 1 to 4** | **154** | **308 ms** | **327 ms** | **0** | 1 → 3 at +30 s, 4 at +60 s |
| HPA, first version (no connection recycling) | 101 | 471 ms | 690 ms | 0 | 1 → 3 at +40 s, but one pod did all the work (369m CPU vs 3m, 3m) |

- **Why 4 replicas only reach 154 req/s here: the test runs out of users, not the
  Gateway.** 48 users who each wait ~0.31 s for an answer can send at most 48 ÷ 0.31 ≈ 155
  requests a second, however many pods there are. So this table shows latency recovering
  (p95 673 → 327 ms, back to the stub's own 0.3 s), not capacity; the k6 table above shows
  capacity. Adding users to this Python load generator didn't help: at 192 users it used
  all of its 1 CPU and sent only 67 req/s.
- **Timeline of the HPA run** (load starts at 15 s): replicas 1 → 3 ready at 45 s, 4 at
  75 s; p95 went from 690 ms (one pod at 129% of its CPU request) to 365 ms in the 50 s
  window and 323 ms from 60 s on. 18,461 requests, 0 errors.
- **What the first version got wrong:** kube-proxy spreads *connections*, not requests,
  and the load generator (like any real client with a connection pool) kept its
  connections on the first pod. The HPA added pods and they sat at 3m CPU. Fix: the
  Gateway closes about 1 in 20 keep-alive connections (`max_requests_per_connection`), so
  clients reconnect and land on new pods. Raw data: `k8s-hpa.json`,
  `k8s-hpa-no-recycle.json` in `packages/gateway/results/`.

### Safety and the live demo

| Check | Result |
|---|---|
| Triage's service account, `kubectl auth can-i` ([check-rbac.sh](check-rbac.sh)) | 14 of 14 as expected: may list/get pods, pods/log, events in `pagerless-sandbox`; may **not** delete pods, exec, patch or scale deployments, read Secrets or ConfigMaps, or read any other namespace or nodes |
| Requests the Kubernetes tools can send (unit test) | GET only, only under `/api/v1/namespaces/pagerless-sandbox/` |
| Bad service names (`payments`, `checkout,app!=x`, `../../secrets`) | rejected before any API call |
| Injected instruction in a pod log or event | returned verbatim inside an `untrusted` result (unit tests); the agent's existing guard and approval step apply |
| Fault → alert at Triage, in the cluster | 34 s (`inject pool` at 22:27:05, first incident 22:27:39) |
| Agent on a real alert, in the cluster (CheckoutDBPoolSaturated) | root cause "reconcile-orders transaction idle in transaction holding the pool", 5 tool calls (deploys, **pod logs from the Kubernetes API**, **pod status: ready=false**, runbooks x2), 6 steps, 16.8 s, 0 wasted; proposed `terminate_transaction reconcile-orders`, approved, **simulated only** |
| Alert grouping ([ADR 0011](../../docs/adr/0011-alert-grouping.md)) on in the cluster | one pool fault fired 3 alerts (pool saturated, latency, error rate) → **1 agent run**, the other two marked `grouped`; same root cause and proposal |
| Pods with a Kubernetes API token | only `triage` (every other pod sets `automountServiceAccountToken: false`) |

### What was verified where

- **Run here (Linux cloud VM):** everything in the tables above: the cluster, the chart,
  probes, the HPA load test, the RBAC checks, and the agent on a real alert with Gemini.
- **Needed workarounds only on that VM, not in the repo:** the VM uses cgroup v1, so the
  kind node needed `failCgroupV1: false` and a runc wrapper; registry.k8s.io and the
  internet were not reachable from inside the cluster, so images were pre-loaded and the
  Gateway's Gemini calls went through a relay to the VM's proxy. `up.sh` takes overrides
  (`KIND_CONFIG`, `KIND_IMAGE`, `BUILD`, `METRICS_SERVER_IMAGE`) for such machines.
- **Not yet run on the M1 Mac.** The Mac uses arm64 images (built locally by `up.sh`) and
  Docker Desktop's VM; expect different absolute req/s (more cores, different CPU), the
  same shape.

### Hardware

4 vCPU / 16 GB Linux VM (Firecracker), Docker 29, kind v0.33.0, Kubernetes v1.37.0, Helm 4.3.
