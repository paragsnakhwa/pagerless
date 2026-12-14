# Pagerless

**An AI helper for the engineer who gets paged at 3 AM.** It reads the alert, looks
through real runbooks and past postmortems, investigates with read-only tools, and
proposes a fix that a human must approve, then carries out the approved fix safely even if
the process running it crashes. It is built as five connected parts, and every
part is measured against a simpler baseline, so each claim below has a number behind it.

| Part | In plain words | Package |
|---|---|---|
| **Copilot** | Ask a question, get a short answer that cites the runbook section it came from, or "not in the docs" | `packages/copilot` |
| **Bench** | The test harness: 80 graded questions, scores for every part, and a CI check that fails a PR if quality drops | `packages/bench` |
| **Triage** | An agent that investigates an incident with 5 read-only tools and asks a human before any action; approved actions run through a crash-safe executor | `packages/triage` |
| **Sift** | A small model fine-tuned to turn a messy alert or log into clean incident JSON | `packages/sift` |
| **Gateway** | One front door for every model call: picks a cheap or strong model, caches repeats, limits greedy clients, fails over | `packages/gateway` |

Shared types (`Incident`, `Citation`, `ModelClient`) live in `packages/core`. Design and
plan: [docs/PLAN.md](docs/PLAN.md). Write-ups: [docs/writeups/](docs/writeups/).
Run it live: [docs/DEMO.md](docs/DEMO.md) (services, setup, local walkthrough). What it costs to run on Gemini only: [docs/DEPLOYMENT_COSTS.md](docs/DEPLOYMENT_COSTS.md).

## Flow 1: an engineer asks Copilot

```mermaid
flowchart LR
  Q(["👤 Engineer<br/>asks a question"]) -->|1| R[["Search<br/>keywords + meaning"]]
  R -->|2| K[["Rerank<br/>keep best 5 sections"]]
  K -->|3| D{"Good enough<br/>match?"}
  D -->|"4a no"| N(["'Not in the docs'"])
  D -->|"4b yes"| G[/"Gateway → model<br/>writes cited answer"/]
  G -->|5| C[["Check citations<br/>drop any not retrieved"]]
  C -->|6| A(["Answer with<br/>[runbook#section] links"])

  classDef person fill:#dbeafe,stroke:#1d4ed8,color:#0f172a
  classDef step fill:#f1f5f9,stroke:#475569,color:#0f172a
  classDef model fill:#ede9fe,stroke:#6d28d9,color:#0f172a
  classDef safe fill:#dcfce7,stroke:#15803d,color:#0f172a
  class Q,A,N person
  class R,K,C step
  class G model
  class D safe
```

## Flow 2: an alert fires, Triage investigates, a human approves

```mermaid
flowchart LR
  AL(["🔔 Alert<br/>Prometheus → Alertmanager"]) -->|1| S[/"Sift<br/>alert → Incident JSON"/]
  S -->|2| T[/"Triage agent<br/>plan → tool → plan"/]
  T <-->|3| M[["5 read-only tools<br/>metrics · logs · deploys · pods · runbooks"]]
  M -.->|"3a runbooks"| CP[["Copilot search"]]
  T -->|4| P{"Code guard<br/>is the action grounded?"}
  P -->|5| H(["👤 Engineer<br/>approve / reject"])
  H -->|6| EX[["Durable executor<br/>Postgres · idempotency keys · undo"]]
  EX -->|7| SVC(["Service changed once<br/>even if a worker dies"])

  classDef person fill:#dbeafe,stroke:#1d4ed8,color:#0f172a
  classDef step fill:#f1f5f9,stroke:#475569,color:#0f172a
  classDef model fill:#ede9fe,stroke:#6d28d9,color:#0f172a
  classDef safe fill:#dcfce7,stroke:#15803d,color:#0f172a
  class AL,H,SVC person
  class M,CP,EX step
  class S,T model
  class P safe
```

Shapes and colours mean the same in both: rounded blue = a person or an input/output,
grey box = plain code, purple slanted = a model call (always through the Gateway), green
diamond = a safety check. Sift runs optionally in front of Triage (`PAGERLESS_SIFT=1`) to
extract structured fields for alert grouping; when disabled or unavailable, Triage falls
back directly to alert labels and the raw alert payload. Without `PAGERLESS_ACTIONS_DSN`
step 6 records the approved action as simulated instead of running it.

## Results at a glance

All model numbers use Google Gemini models (the only API key available). Full tables,
caveats and reproduce commands are in each part's README.

| Part | Headline result | Baseline | Honest limit |
|---|---|---|---|
| [Copilot](packages/copilot/README.md#results) | Right document ranked first more often: MRR **0.98**, nDCG@10 **0.96**; refused **12/12** out-of-scope questions; **$0.0008** per answer | Keyword search alone: MRR 0.94, nDCG@10 0.93 | 80 questions drafted by Claude, reviewed by me; Gemini grading Gemini |
| [Bench](packages/bench/README.md#results) | CI gate runs in **~2 s** with no model downloads and **blocked** a chunking change that cut recall@5 by 5 points | No gate | Second judge (Gemma 4) agrees with the first (kappa 0.64) but both are Google models; vs my labels kappa 0.10 (24 of 25 were fives) |
| [Triage](packages/triage/README.md#results) | Root cause right in **42/45** runs (93%, 15 scenarios × 3); **0/30** injection attacks reached approval; **$0.02** per incident | Weaker planner (Flash-Lite, 8 scenarios): 62%, 2/10 attacks got through | Relevant runbook cited only 49%; scenarios and grading keywords are mine |
| [Triage actions](packages/triage/README.md#durable-actions-under-chaos-pagerless-triage-chaos-2026-12-12) | Approved actions survive worker crashes: **0** duplicate changes in **122** mid-action kills (`kill -9`, every crash point, frozen workers); recovery about one lease (**2.0 s** p50, 2.4 s p95) | Same kills without idempotency keys: **37 of 39** runs applied a change twice (extra restarts, double pages) | Demo service keeps keys in memory; one machine, real processes |
| [Sift](packages/sift/README.md#results) | Fine-tuned 1.5B model: **82.8%** field accuracy vs Gemini Flash **82.0%**, at **$0.15** vs $3.17 per 1,000 alerts | Regex rules: 74% on known formats, **34%** on new ones | Loses on real logs from unseen systems (56% vs 83%); 70 of 133 Gemini labels hand-checked |
| [Gateway](packages/gateway/README.md#results) | In front of vLLM on one GPU: **38 req/s**, 0% errors up to 256 users, no added latency up to 64; **0%** errors when the GPU server was killed | Direct to vLLM: 49 req/s (the single-process Gateway saturates first) | Routing (−40%) and cache (−37 to −52%) savings come from simulated backends |
| [Kubernetes](deploy/k8s/README.md#results) | 4 Gateway pods served **387 req/s** vs **97** for one (3.9x); autoscaling 1 → 4 brought p95 back from **673 ms to 327 ms** within 45 s; Triage reads live pods, logs and events with a role that passed **14/14** read-only checks | 1 fixed Gateway pod: 104 req/s, p95 673 ms | Measured on a 4-CPU cloud VM with a fake 0.3 s model; not yet on the Mac |

## Tech stack

```mermaid
flowchart TB
  subgraph Services["Python services (FastAPI, uv workspace)"]
    CP2["Copilot<br/>bm25s · bge-small · LanceDB · MiniLM reranker"]
    TR["Triage<br/>LangGraph agent · MCP server"]
    SF["Sift<br/>Qwen2.5-1.5B + LoRA (PyTorch, PEFT)"]
  end
  GW["Gateway<br/>routing · semantic cache · token limits · fallback · circuit breaker"]
  RD[("Redis<br/>shared cache + limits")]
  subgraph Models
    GM["Gemini API<br/>Flash-Lite / Flash"]
    VL["vLLM on a rented GPU<br/>(load test)"]
    LC["llama.cpp<br/>(laptop)"]
  end
  subgraph Obs["Observability"]
    OT["OpenTelemetry Collector"] --> PX["Phoenix<br/>traces"]
    OT --> PR["Prometheus"] --> GF["Grafana<br/>dashboard"]
  end
  BN["Bench<br/>golden set · judge · CI gate (GitHub Actions)"]
  Services --> GW --> Models
  GW <--> RD
  Services -. spans .-> OT
  GW -. spans .-> OT
  BN -. scores .-> Services
```

| Layer | What we use | Why |
|---|---|---|
| Search | `bm25s` keywords + `bge-small` embeddings in LanceDB, fused with RRF, MiniLM cross-encoder rerank | Runs on a laptop CPU; no search server |
| Agent | LangGraph (budgets, checkpoints, `interrupt()` for approval), official MCP Python SDK | Small graph you can explain node by node; tools usable from any MCP client |
| Fine-tune | Plain PyTorch loop with PEFT LoRA on one rented RTX 4090 (~8 min per adapter, ~$0.80 total) | Shows the loop a trainer hides |
| Serving | Own FastAPI Gateway (async httpx, streaming), Redis, vLLM on a rented A40, llama.cpp locally | The Gateway hides which backend answers |
| Observability | OpenTelemetry (GenAI attributes), Phoenix, Prometheus, Grafana, Alertmanager | One trace per request or incident |
| Engineering | Python 3.12, uv, Ruff, mypy, pytest, Docker Compose, GitHub Actions | CI never downloads a model |

## Quickstart

```bash
uv sync
uv run pytest -q          # fast tests; model-backed tests are marked `slow`
uv run ruff check . && uv run mypy
```

## Try it in a browser

Two small web pages, no framework. Both need a model key (`GEMINI_API_KEY`, or `PAGERLESS_GATEWAY_URL`) for real answers.

**Copilot: ask a question, get a cited answer** (needs the index once, about 1 minute):

```bash
uv sync --all-packages --all-extras
uv run python -m pagerless_copilot build-index
uv run python -m pagerless_copilot serve          # open http://localhost:8100
```

![Copilot page](docs/img/copilot-ui.png)

**Triage: alert in, diagnosis, approve or reject** (the live demo stack, with the agent on):

```bash
export GEMINI_API_KEY=...   # the agent's model
PAGERLESS_TRIAGE_AGENT=1 docker compose -f deploy/docker-compose.yml up -d --build checkout prometheus alertmanager triage
# open http://localhost:8080 and click "DB pool exhausted", or inject a real fault:
uv run pagerless-demo inject pool                 # the alert reaches the page in about 45 s
```

![Triage page, waiting for approval](docs/img/triage-ui-approve.png)
![Triage page, after approval](docs/img/triage-ui-done.png)

The page lists each incident, shows the agent's diagnosis and evidence, and asks you to approve or reject each proposed action. Approved actions are simulated unless you also start `postgres` and `triage-worker` with `PAGERLESS_ACTIONS_DSN` set (see the compose file header); then they change the checkout service for real and the page shows each run's status. For traces open Phoenix (`http://localhost:6006`) and for the dashboard Grafana (`http://localhost:3000`); see "Follow one request end to end" below.

## Follow one request end to end (tracing)

Every Copilot question becomes **one trace**: a tree of timed steps ("spans") that shows
where the time went, which documents each stage picked, and what the model call cost.
Later parts (Sift, the Triage agent's steps and tool calls, the Gateway, human approval)
add their spans to the same tree, so one incident reads top to bottom in one view.

```
copilot.ask                      1.2 s   question in, answer out
├── copilot.retrieve             1.1 s   mode, top-5 chunk ids and scores
│   ├── copilot.bm25             0.6 ms  keyword search
│   ├── copilot.dense             37 ms  embedding search
│   ├── copilot.fuse             0.1 ms  rank fusion (RRF)
│   └── copilot.rerank           1.1 s   cross-encoder, keeps 5
└── copilot.answer               0.6 ms  abstained?, citations kept / dropped
    └── chat copilot-answer              model, input/output tokens, cost (if priced)
```

**1. Start the viewers** (Docker; about 0.5 GB for traces only, 0.85 GB with Grafana):

```bash
docker compose -f deploy/docker-compose.yml up -d phoenix otel-collector            # traces
docker compose -f deploy/docker-compose.yml up -d prometheus grafana                # + dashboard
```

**2. Ask a question with telemetry on.** Telemetry is off unless this variable is set, so
tests and CI never need a collector:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
uv run python -m pagerless_copilot ask "etcd lost quorum, the Kubernetes API is read only. What now?"
# ... answer ...
# trace id: 6a0f09da90dac3137890c2e394e74e77
```

Without `PAGERLESS_GATEWAY_URL` (the Gateway, which uses `GEMINI_API_KEY`) or
`ANTHROPIC_API_KEY`, the answer step uses a stub that calls no model and reports no cost, so the trace shape is the same and nothing is made up.

**3. Open the trace** in Phoenix at <http://localhost:6006> → project **pagerless** →
Traces, and paste the trace id into the search box. Click a span to see its attributes
(retrieved chunk ids and scores, tokens, cost, abstention reason).

![One Copilot trace in Phoenix](docs/images/phoenix-trace.png)

**4. Watch the totals** in Grafana at <http://localhost:3000> (opens on the Pagerless
dashboard): requests, errors, cost per request, cache hit rate, p95 latency per stage.

![Pagerless dashboard in Grafana](docs/images/grafana.png)

Jaeger works as a fallback viewer: `TRACES_BACKEND=http://jaeger:4318 docker compose -f
deploy/docker-compose.yml --profile jaeger up -d jaeger otel-collector`, then
<http://localhost:16686>. How it is wired and what it costs: [core README](packages/core/README.md#tracing)
and [ADR 0013](docs/adr/0013-tracing-and-dashboards.md).

## Hardware

Built for an M1 Mac with 8 GB of RAM. Index builds, judge runs and load generators ran in a
4 vCPU cloud container; fine-tuning on one rented RTX 4090 and the load test on one rented
A40 (RunPod, about $1 of GPU time in total).
