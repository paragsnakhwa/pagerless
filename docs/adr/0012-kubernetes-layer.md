# ADR 0012: Kubernetes layer on kind with one Helm chart, read-only cluster tools for Triage

Status: accepted, 2026-12-07

## Context

The plan kept a Kubernetes layer as a stretch (kind + Helm, probes, an HPA on the Gateway
with a load test, read-only kubectl tools in Triage), which was implemented on 2026-12-07.
Constraints: an 8 GB M1 Mac (so no model runs in the cluster), no image
registry needed for a laptop demo, and the alert-grouping work running in parallel in the
Triage webhook.

## Decision

- **kind, one node, one Helm chart** (`deploy/helm/pagerless`). One chart instead of one per
  service: the services are released together and share values (namespace, Gemini secret,
  OTel endpoint). Fixed resource names (`gateway`, `triage`, ...) instead of release-prefixed
  ones, because there is one install per cluster and the names appear in configs and docs.
  Images are built locally and loaded into the node (`kind load`), so no registry or GHCR
  login is needed. `deploy/k8s/up.sh` does cluster, images, metrics-server, secret and chart.
- **What runs in the cluster:** Copilot (web page + `/ask`), the Triage webhook and agent,
  the Gateway (with an HPA), Redis (the Gateway's rate limits, shared by replicas), the OTel
  collector, a fake model server for load tests, and the live demo (checkout service in its
  own `pagerless-sandbox` namespace, Prometheus, Alertmanager). About 1 GiB of memory in use,
  2.3 GiB of limits at four Gateway replicas.
- **Models stay outside.** Gemini is called over the API through the Gateway; Sift
  (llama.cpp) and vLLM are not in the cluster; Phoenix is optional (768 MiB).
- **Copilot runs keyword search only in the cluster** (`serve --mode bm25`): no torch, no
  index build, ~150 MiB instead of ~1 GB. BM25 was already Triage's runbook search; Copilot
  loses the reranker's gain (MRR 0.94 vs 0.98 on the golden set) and the score-based
  abstention gate, and relies on the answer model's own refusals (12/12 on the golden set).
- **Gateway: no semantic cache in the cluster** (the embedder needs torch). Rate limits move
  to Redis so that adding replicas doesn't multiply each client's allowance.
- **Read-only cluster tools for Triage.** A `KubernetesBackend` answers `get_pod_status` and
  `search_logs` from the Kubernetes API and adds a sixth tool, `get_events`; metrics and
  deploys still come from Prometheus and the demo. Read-only is enforced three times: the
  client has only a GET method, the Role grants only `get`/`list` on `pods`, `pods/log` and
  `events` in `pagerless-sandbox`, and service names are checked against a fixed list before
  they reach a label selector. `get_events` is registered only for this backend, so the
  simulator (and every Bench number) keeps exactly five tools. Event text is untrusted, like
  logs. Plain httpx instead of the `kubernetes` client package: three GET calls don't need a
  40k-line dependency, and the small client is easy to audit.
- **Load test inside the cluster.** A Job runs the load generator against the Gateway
  Service (port-forward would be the bottleneck) and samples the Deployment and HPA through
  the API with its own read-only service account. The Gateway's `loadtest` route points at
  the model stub (0.3 s per answer), so the test measures the Gateway and its scaling, not
  a provider.

## Found while measuring

- **New replicas got no traffic.** kube-proxy balances TCP connections, not requests; a
  client with pooled keep-alive connections stays on the pod it first reached. In the first
  HPA run the HPA went from 1 to 3 replicas and nothing changed: one pod at 369m CPU, two at
  3m, req/s and p95 flat. Fix: the Gateway answers about 1 in N requests with
  `Connection: close` (`max_requests_per_connection`, 20 in the chart; stateless, random),
  so clients reconnect and spread. The alternatives were an L7 proxy or service mesh in
  front (more moving parts than the cluster itself) or client-side balancing over a
  headless Service (every caller would need it).
- **A liveness probe on a dependency hides the incident.** The demo's `/healthz` fails while
  the DB pool is exhausted. As a liveness probe it made Kubernetes restart checkout every
  ~30 s, which cleared the fault and turned the incident into a restart loop. Now readiness
  uses `/healthz` (the pod shows not Ready, which Triage reads) and liveness only checks
  the port; the Service publishes not-ready pods so Prometheus keeps scraping.
- **Scale-in dropped requests.** Removing a replica while it still had connections gave 45
  errors in one 10 s window. A 5 s `preStop` sleep lets endpoints update before uvicorn
  stops.
- **`helm upgrade --reuse-values` ignores new chart defaults**, so a new value silently
  rendered as null. The scripts use `--reset-then-reuse-values`.

## Consequences

- Kubernetes adds about 0.6 GB on the Mac; stop the Compose stack while kind runs.
- Triage's investigation in the cluster reads real pod state, logs and events; the agent
  itself is unchanged (it lists tools from the MCP server).
- Not done: GHCR image pushes, NetworkPolicies, a cluster-level Grafana dashboard, running
  the full Copilot pipeline in the cluster. Out of scope as before: managed clusters,
  ArgoCD, GPU nodes, kube-prometheus-stack.
