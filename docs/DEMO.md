# Local Demo & Setup Guide

How to run Pagerless end to end locally with Docker Compose (or on Kubernetes with `kind` + Helm), inject faults, approve simulated mitigations, and inspect OpenTelemetry traces and Grafana dashboards.

## 1. Services overview

The full local stack runs **7 Docker Compose containers** plus **2 host processes** (Gateway and Copilot). Three additional components (Redis, Sift via `llama-server`, and Jaeger) are optional.

| # | Service | Runs as | Port | Purpose |
|---|---|---|---|---|
| 1 | `checkout` (demo target service) | container | 8000 | Fault-injectable FastAPI service |
| 2 | `prometheus` (metrics + alert rules) | container | 9090 | Scrapes checkout and evaluates alert rules |
| 3 | `alertmanager` | container | 9093 | Routes firing alerts to Pagerless webhook |
| 4 | `triage` (webhook + agent + approval UI) | container | 8080 | Receives alerts, runs investigation, serves UI |
| 5 | `otel-collector` | container | 4318 | Receives OTLP spans and derives metrics |
| 6 | `phoenix` (trace viewer) | container | 6006 | Inspects GenAI/agent traces |
| 7 | `grafana` (dashboard) | container | 3000 | Latency, request, cache, and cost metrics |
| 8 | Copilot (`python -m pagerless_copilot serve`) | host process | 8100 | Grounded runbook Q&A UI |
| 9 | Gateway (`pagerless-gateway`) | host process | 8090 | Unified model proxy, cache, limits, tracing |
| optional | `redis` | container | 6379 | Shared semantic cache and Lua token buckets |
| optional | Sift (`llama-server` with 4-bit GGUF) | host process | 8091 | Local fine-tuned alert-to-JSON extraction |
| optional | `jaeger` (`--profile jaeger`) | container | 16686 | Alternative trace viewer |

**Minimal stack (4 containers, no Gateway):** start only `checkout`, `prometheus`, `alertmanager`, and `triage` with `GEMINI_API_KEY` set. Triage calls Gemini directly without the Copilot UI, Phoenix traces, or Grafana dashboard.

On an 8 GB machine, container limits total ~2.5 GB, and Gateway/Copilot each load a small embedding model. Stop Copilot (`Ctrl-C`) when switching to the incident triage stack if memory is tight.

## 2. Architecture diagram

```mermaid
flowchart LR
  ENG(["👤 Engineer"])
  subgraph DOCKER["Docker Compose containers"]
    CK["checkout<br/>demo service :8000"]
    PM["prometheus :9090"]
    AM["alertmanager :9093"]
    TR["triage<br/>webhook + agent + UI :8080"]
    OC["otel-collector :4318"]
    PX[("phoenix :6006<br/>traces")]
    GF["grafana :3000"]
  end
  subgraph HOST["Host processes"]
    GWY{{"Gateway :8090"}}
    CP{{"Copilot UI :8100"}}
  end
  GEM[/"Gemini API<br/>Flash-Lite · Flash"/]

  ENG -->|"1 inject fault"| CK
  PM -->|"2 scrapes"| CK
  PM -->|"3 alert fires"| AM
  AM -->|"4 webhook POST /alerts"| TR
  TR -->|"5 model calls"| GWY
  GWY -->|"6"| GEM
  TR -->|"7 proposes action"| ENG
  ENG -->|"8 approve (simulated)"| TR
  TR -.->|"9 spans"| OC
  GWY -.->|"9 spans"| OC
  OC -->|"10"| PX
  OC -->|"10 metrics"| PM
  PM -->|"11"| GF
  ENG -->|"A ask question"| CP
  CP -->|"B"| GWY

  classDef person fill:#dbeafe,stroke:#1d4ed8,color:#0f172a
  classDef box fill:#f1f5f9,stroke:#475569,color:#0f172a
  classDef host fill:#fef9c3,stroke:#a16207,color:#0f172a
  classDef model fill:#ede9fe,stroke:#6d28d9,color:#0f172a
  class ENG person
  class CK,PM,AM,TR,OC,GF,PX box
  class GWY,CP host
  class GEM model
```

## 3. Environment variables

| Variable | Scope | Effect |
|---|---|---|
| `GEMINI_API_KEY` | Host shell & Compose | Authenticates Gemini calls from Gateway or Triage |
| `PAGERLESS_TRIAGE_AGENT=1` | `triage` container | Enables the LangGraph investigation loop (otherwise alerts are only recorded) |
| `PAGERLESS_GATEWAY_URL` | `triage` / `copilot` | Routes model calls through the Gateway (`http://host.docker.internal:8090` from containers, `http://localhost:8090` on host) |
| `PAGERLESS_GATEWAY_HOST=0.0.0.0` | Gateway process | Allows Docker containers to reach the host Gateway (use only on trusted networks) |
| `TRIAGE_OTLP_ENDPOINT=http://otel-collector:4318` | `triage` container | Exports Triage OpenTelemetry spans |
| `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` | Host processes | Exports Gateway and Copilot OpenTelemetry spans |
| `PAGERLESS_GATEWAY_RPM` / `PAGERLESS_GEMINI_RPM` | Optional | Set to `10` on Gemini free tier (paid-tier default is `120`) |
| `PAGERLESS_REDIS_URL=redis://localhost:6379` | Gateway process | Stores semantic cache and token buckets in Redis |
| `PAGERLESS_SIFT=1`, `PAGERLESS_SIFT_URL=http://localhost:8091/v1` | Optional | Enables local Sift extraction before Triage |
| `PAGERLESS_GROUP=1` | `triage` container | Groups cascading alerts by service + component before running the agent |

If both `GEMINI_API_KEY` and `ANTHROPIC_API_KEY` are set, use `PAGERLESS_PROVIDER=gemini` (or `anthropic`) to select the route table explicitly.

## 4. Quickstart (Docker Compose)

One-time setup:

```bash
uv sync --all-packages --all-extras
uv run python -m pagerless_copilot build-index          # ~1 min; builds local LanceDB + BM25 index
docker compose -f deploy/docker-compose.yml pull
docker compose -f deploy/docker-compose.yml build checkout triage
```

Start the stack (using separate terminals for host processes):

1. **Export API credentials:**
   ```bash
   export GEMINI_API_KEY=...
   export PAGERLESS_PROVIDER=gemini
   ```
2. **Start the Gateway** (Terminal A):
   ```bash
   export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
   PAGERLESS_GATEWAY_HOST=0.0.0.0 uv run pagerless-gateway        # :8090
   ```
3. **Start the Compose containers** (Terminal B):
   ```bash
   export PAGERLESS_TRIAGE_AGENT=1
   export PAGERLESS_GATEWAY_URL=http://host.docker.internal:8090
   export TRIAGE_OTLP_ENDPOINT=http://otel-collector:4318
   docker compose -f deploy/docker-compose.yml up -d --build \
     checkout prometheus alertmanager triage otel-collector phoenix grafana
   docker compose -f deploy/docker-compose.yml ps
   ```
4. **Start the Copilot UI** (Terminal C):
   ```bash
   PAGERLESS_GATEWAY_URL=http://localhost:8090 OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
     uv run python -m pagerless_copilot serve                     # :8100
   ```

## 5. End-to-end walkthrough

1. **Copilot Q&A** — open <http://localhost:8100>:
   - Ask an in-scope question such as *"etcd lost quorum, the Kubernetes API is read only. What now?"* to inspect grounded `[runbook#section]` citations.
   - Ask an out-of-scope question such as *"How do I configure Kafka tiered storage?"* to verify abstention (`"not in the docs"`).
2. **Inject a live fault** into `checkout`:
   ```bash
   uv run pagerless-demo inject pool     # alternatives: latency, bad-config
   ```
   Watch Prometheus (<http://localhost:9090/alerts>) transition from pending to firing (~35–45 s), then open Triage (<http://localhost:8080>) to inspect the agent's diagnosis, tool evidence, and proposed action. Approving records a simulated action without mutating infrastructure, unless the durable executor is running (`postgres` + `triage-worker` with `PAGERLESS_ACTIONS_DSN`; see [ADR 0014](adr/0014-durable-action-execution.md)), in which case the checkout service is changed for real and each run's status appears on the page.
3. **Inspect traces and metrics:**
   - Open Phoenix (<http://localhost:6006>, project `pagerless`) to trace the alert from webhook → agent steps → MCP tools → Gateway → model call.
   - Open Grafana (<http://localhost:3000>) for latency, cache hit rate, and cost panels.
4. **Clear faults or replay recorded alerts:**
   ```bash
   uv run pagerless-demo clear
   # Offline replay without waiting on Prometheus:
   uv run pagerless-demo replay deploy/demo/alerts/checkout-pool-exhausted.json
   ```

## 6. Optional wiring (Alert Grouping & Local Sift)

**Alert grouping (`PAGERLESS_GROUP=1`):** pass a small Compose override to group cascading alerts before triggering Triage:

```bash
cat > /tmp/group.yml <<'EOF'
services:
  triage:
    environment:
      PAGERLESS_GROUP: "1"
EOF
docker compose -f deploy/docker-compose.yml -f /tmp/group.yml up -d triage
```

You can also evaluate grouping rules offline on the recorded 48-alert burst with no model calls: `uv run bench triage-grouping offline`.

**Local Sift (`llama-server`):**

```bash
packages/sift/scripts/build-gguf.sh <adapter-dir> <llama.cpp-dir> .cache/sift
llama-server -m .cache/sift/sift-r32-q4_k_m.gguf --alias sift --port 8091 -c 2048 -np 1
PAGERLESS_SIFT_URL=http://localhost:8091/v1 PAGERLESS_GATEWAY_HOST=0.0.0.0 uv run pagerless-gateway
export PAGERLESS_SIFT=1
```

## 7. Kubernetes path (`kind` + Helm)

Replaces the Compose stack (stop Compose first with `docker compose -f deploy/docker-compose.yml down`). Full details and benchmarks: [deploy/k8s/README.md](../deploy/k8s/README.md).

```bash
brew install kind kubectl helm          # once
export GEMINI_API_KEY=...               # optional; without it, routes use the stub
deploy/k8s/up.sh                        # creates cluster, loads images, installs Helm chart
kubectl -n pagerless port-forward svc/triage 8080:8080
kubectl -n pagerless-sandbox port-forward svc/checkout 8000:8000
uv run pagerless-demo inject pool
```

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No incident after 90 s | Alert rule still pending, or Alertmanager cannot reach `triage` | Check <http://localhost:9090/alerts> and `docker compose -f deploy/docker-compose.yml logs alertmanager triage`, or use `pagerless-demo replay` |
| Incident appears but no diagnosis | `PAGERLESS_TRIAGE_AGENT` unset or missing API key | Export `PAGERLESS_TRIAGE_AGENT=1` and recreate `triage` |
| Diagnosis errors or hangs | Gemini 429 on free tier or invalid key | Set `PAGERLESS_GATEWAY_RPM=10` and verify `GEMINI_API_KEY` |
| `triage` cannot reach Gateway | Gateway bound to `127.0.0.1` | Start Gateway with `PAGERLESS_GATEWAY_HOST=0.0.0.0` or unset `PAGERLESS_GATEWAY_URL` |
| Phoenix empty | OTLP endpoint env var not set | Set `OTEL_EXPORTER_OTLP_ENDPOINT` / `TRIAGE_OTLP_ENDPOINT` and restart |
| Grafana panels empty | Collector or Prometheus not running, or no requests sent | Confirm both containers are up and send a test query |
| Copilot page errors on load | Search index not built | Run `uv run python -m pagerless_copilot build-index` |
| Port already in use | Another process bound to 8000/8080/9090/6006/3000 | Inspect with `lsof -i :<port>` and stop the conflicting process |
| Fault keeps firing | Previous fault still active | Run `uv run pagerless-demo clear` |
