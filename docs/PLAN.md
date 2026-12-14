# Pagerless — Architecture and Design Spec

Architecture overview and component specifications across all five services and the Kubernetes deployment layer. Detailed trade-offs and measured outcomes for each decision live in [`docs/adr/`](adr/).

## Summary

Pagerless is an incident-response platform built as five services sharing one model gateway, one evaluation harness, and one distributed trace store.

The design centers on three engineering principles:

1. **Every component is measured against a simpler baseline** (BM25 vs. hybrid + rerank, rules/regex vs. LoRA vs. frontier model, cache on vs. off, single-pod vs. HPA), and retrieval regressions fail CI.
2. **Services are wired like a cohesive platform:** all model calls pass through the Gateway (`ModelClient`), all spans land in one OpenTelemetry trace, and Bench scores every subsystem.
3. **Safety and cost are enforced in code:** read-only tool allowlists, mandatory human approval before any action (simulated, or run by a crash-safe executor), per-request token/cost budgets, and grounded citations or explicit abstention.

## Architecture and data flow

The Gateway is the spine: no service calls a model provider directly, so routing, semantic caching, distributed rate limits, circuit breakers, and cost tracing are implemented once and shared across live and evaluation traffic.

```mermaid
flowchart TB
  subgraph IP["Incident path"]
    A["Alert<br/>raw logs, JSON"] --> S["Sift<br/>LoRA to Incident"] --> T["Triage agent<br/>LangGraph"]
    T <--> M["MCP tools<br/>5 read-only (+ get_events in K8s)"]
    T -- "proposes, waits for approval" --> E["Engineer<br/>approves action"]
  end
  subgraph RAG["Copilot: RAG pipeline"]
    C1["Corpus<br/>pinned docs"] --> C2["Chunk<br/>by heading"] --> C3["Retrieve<br/>BM25 + dense"] --> C4["Fuse<br/>RRF, top 30"] --> C5["Rerank<br/>keep top 5"] --> C6["Answer<br/>cited, or abstain"]
  end
  M -- "search_runbooks" --> RAG
  subgraph GW["Gateway: OpenAI-compatible proxy, logical model names"]
    G1["routing"] ~~~ G2["semantic cache"] ~~~ G3["token rate limits"] ~~~ G4["fallback + breaker"]
  end
  IP -- "model calls" --> GW
  RAG -- "model calls" --> GW
  subgraph MD["Models"]
    F["Gemini API<br/>answers, planner, judge"] ~~~ L["Local llama.cpp<br/>1.5B + Sift GGUF"] ~~~ V["vLLM on GPU<br/>load testing"] ~~~ X["Embed + rerank<br/>bge-small, MiniLM"]
  end
  GW --> MD
  subgraph BN["Bench: evals and observability"]
    B1["Golden set<br/>80 graded Qs"] --> B2["Runners<br/>each service"] --> B3["Metrics<br/>recall, MRR, nDCG"] --> B4["LLM judge<br/>human + Gemma check"] --> B5["CI gate<br/>fails on drop"]
    B6["Telemetry: one OTel trace per incident in Phoenix (Jaeger fallback); Grafana for latency and cost"]
  end
  subgraph K8S["Kubernetes (kind + Helm)"]
    K1["Copilot API"] ~~~ K2["Triage MCP + RBAC"] ~~~ K3["Gateway + HPA"] ~~~ K4["OTel collector"]
  end
  K8S -. runs .- GW
  BN -. scores .-> IP
  BN -. scores .-> RAG
```

**Incident path:**
1. An alert arrives (Alertmanager JSON or raw logs). Sift optionally extracts a typed `Incident` (`service`, `severity`, `symptom`, `error_signature`, `suspected_component`) and powers alert grouping (`PAGERLESS_GROUP=1`). If Sift is off or unavailable, Triage falls back cleanly to alert labels and the raw alert payload.
2. Triage investigates with read-only MCP tools (metrics, logs, recent deploys, pod status, and Kubernetes events in cluster mode). `search_runbooks` queries Copilot's retrieval index.
3. Copilot returns a grounded answer citing `[doc-id#section]`, or explicitly abstains (`"not in the docs"`).
4. Triage proposes a diagnosis and typed `ActionProposal`s. Proposals require human approval. Approved actions are simulated by default, or executed by the durable executor (Postgres-backed sagas with idempotency keys and undo steps, [ADR 0014](adr/0014-durable-action-execution.md)) against the demo service's admin API.

**Shared planes:**
- **Gateway:** OpenAI-compatible `/v1/chat/completions` proxy with logical model routes (`sift`, `triage-planner`, `copilot-answer`, `judge`, `auto`), fallback chains, circuit breakers, Redis semantic cache, and atomic Lua token-bucket rate limits.
- **Bench:** Evaluates golden sets, Triage scenarios/injections, Sift extraction accuracy, and alert grouping through the same `ModelClient` / Gateway abstraction so eval traffic matches live traffic.
- **Telemetry:** OpenTelemetry spans with GenAI (`gen_ai.*`) and OpenInference attributes propagated end-to-end via W3C `traceparent`.

## Live demo stack

The live demo runs a real alert path rather than a canned script:

1. **Demo service (`packages/demo`):** FastAPI checkout API exposing Prometheus metrics and a simulated Postgres connection pool.
2. **Prometheus + Alertmanager:** Scrapes `checkout`, evaluates alert rules (`p95 latency`, `error rate`, `DB pool saturation`), and posts webhooks to `POST /alerts`.
3. **Fault injection:** `pagerless-demo inject <pool|latency|bad-config>` triggers real alerts; `pagerless-demo replay <alert.json>` replays recorded Alertmanager payloads deterministically.
4. **Triage + Approval UI:** Investigates live metrics/logs (and live Kubernetes pods/logs/events in cluster mode) and pauses at LangGraph's `interrupt()` for human approval.

## End-to-end tracing

Every incident or Copilot question produces one connected OpenTelemetry trace:

| Span | Key attributes |
|---|---|
| `alert.webhook` (root) | alert name, fingerprint, incident id |
| `sift.parse` | model, tokens, cost, valid JSON |
| `triage.step` (per agent step) | step number, decision, remaining budget |
| `triage.tool.<name>` | tool name, arguments, result size, injection flag |
| `copilot.retrieve` / `copilot.rerank` / `copilot.answer` | top-k doc ids, scores, citations kept/dropped, abstained |
| `gateway.request` | logical model, backend chosen, cache result, tokens, cost, fallbacks |
| `triage.approval` | proposed action, decision, wait time |

- **Viewer:** Arize Phoenix is the primary OTLP trace viewer ([ADR 0013](adr/0013-tracing-and-dashboards.md)), with Jaeger available as a fallback via `TRACES_BACKEND`.
- **Dashboard:** Span-derived metrics flow through the OTel Collector into Prometheus and Grafana (request volume, per-stage p95 latency, tokens, cost, cache hit rate).

## Repository layout

```text
pagerless/
  packages/
    core/        # Pydantic contracts, ModelClient protocol, routing, OTel tracing
    copilot/     # Corpus ingest, BM25 + LanceDB dense, RRF, MiniLM rerank, Q&A API/UI
    bench/       # Golden set v1, IR metrics, claim-level judge, agreement checks, CI gate
    triage/      # Read-only MCP server, simulator/live/K8s backends, LangGraph agent, grouping
    sift/        # Dataset builder, plain PyTorch LoRA training loop, GGUF export, evals
    gateway/     # FastAPI OpenAI-compatible proxy, Redis cache + Lua limits, circuit breaker, load tests
    demo/        # Fault-injectable checkout service and alert replay CLI
  corpus/        # 155 pinned openly licensed runbooks & postmortems + SHA-256 manifest
  deploy/        # Docker Compose, OTel/Grafana configs, kind cluster, Helm chart, k6 scripts
  docs/          # Architecture spec, setup guide, deployment cost model, ADRs, write-ups
```

## Component specifications

### 1. Copilot — Grounded RAG over runbooks and postmortems

| Component | Implementation | Rationale |
|---|---|---|
| Corpus | 18 runbooks (Prometheus Operator, GitLab.com) + 137 postmortems (Wikitech, mybinder.org, Rust, Matrix.org) pinned by commit/revision + SHA-256 manifest ([ADR 0002](adr/0002-corpus-sources-and-licensing.md)) | Real openly licensed pages anyone can verify; pinned hashes make retrieval metrics reproducible |
| Chunking | Heading-aware splitting with `<title> > <section path>` prefixing | Preserves section context for retrieval and produces verifiable `[doc-id#section]` citations |
| Lexical | In-process BM25 (`bm25s` + Snowball stemming) | Zero external server overhead; sub-millisecond retrieval and ~2 s CI gate |
| Dense | `bge-small-en-v1.5` embeddings in embedded `LanceDB` | Fits locally on CPU with exact cosine search and embedder-fingerprint validation |
| Fusion | Custom Reciprocal Rank Fusion (`k=60`) | Explicit, unit-tested, deterministic rank combination |
| Rerank | `ms-marco-MiniLM-L-6-v2` cross-encoder on top 30 → top 5 | Largest ranking lift (multi-hop nDCG@10 `0.74 → 0.92`) and abstention score signal |
| Grounding | Citation post-check stripping unretrieved tags + rerank abstention gate (`-4.0`) | Prevents ungrounded claims or hallucinated runbook references during outages |

### 2. Bench — Evaluation harness and CI gate

| Component | Implementation | Rationale |
|---|---|---|
| Golden set | 80 graded items (`v1.jsonl`) across 5 categories (including 12 unanswerables), TREC-pooled and human-reviewed, 20% held-out test split ([ADR 0004](adr/0004-bench-golden-set-and-gate.md)) | Graded relevance (`1–3`) supports nDCG; unanswerables measure abstention accuracy |
| Retrieval metrics | Document-level `recall@k`, `MRR`, `nDCG@k`, `hit@k`, `precision@k` | Deterministic, zero-cost localization of retrieval regressions |
| LLM Judge | Claim-level faithfulness, citation accuracy, 1–5 correctness, and abstention via `RoutedModelClient`; measured with `gemini-3.5-flash` and cross-checked with `gemma-4-31b-it` + deterministic rules ([ADR 0006](adr/0006-provider-routing-and-gemini.md)) | Decomposing answers into atomic claims explains *why* a score changed; provider routing keeps Anthropic/Gemini swappable via env vars |
| Judge calibration | 25 hand-labeled answers reporting Cohen's kappa and Spearman correlation | Quantifies judge strictness and agreement limits explicitly |
| CI gate | Absolute floors + max-drop thresholds vs. committed BM25 baseline in GitHub Actions (~2 s, no model downloads) | Blocks real retrieval regressions on every PR without GPU or API spend |

### 3. Triage — MCP tools, alert grouping, and ops agent

| Component | Implementation | Rationale |
|---|---|---|
| MCP server | Official Python MCP SDK exposing 5 read-only tools (`query_metrics`, `search_logs`, `list_recent_deploys`, `get_pod_status`, `search_runbooks`) + `get_events` on the Kubernetes backend ([ADR 0005](adr/0005-triage-tools-and-live-demo.md)) | Standard tool boundary usable from both the agent and external MCP clients |
| Backends | Deterministic scenario simulator (15 scenarios + 10 injection cases), live Prometheus/demo backend, and read-only Kubernetes API backend (`pagerless-sandbox` Role) | Repeatable automated scoring plus realistic in-cluster diagnostics |
| Agent loop | LangGraph state machine (`plan → act → review → approve`) with step/tool/token budgets and `interrupt()` checkpointing ([ADR 0008](adr/0008-triage-agent-loop.md)) | Native pause/resume for asynchronous human approval while keeping state transitions explicit |
| Safety | Code-enforced read-only allowlist, fixed metric vocabulary, nonce-wrapped `<untrusted-data>` blocks, structured-target grounding checks, and human-approved execution only (simulated by default; durable executor with idempotency keys when enabled) | Defense in depth that does not rely on prompt compliance alone |
| Alert grouping | Groups cascading alerts by `service + suspected_component` within a 5-minute window, skips `info` noise, and drops re-sends ([ADR 0011](adr/0011-alert-grouping.md)) | Cuts paid agent spend by 85% during alert storms while preserving outage coverage |

### 4. Sift — LoRA fine-tune for alert/log → Incident JSON

| Component | Implementation | Rationale |
|---|---|---|
| Base model | `Qwen2.5-1.5B-Instruct` (Apache-2.0) | Small enough to quantize to 4-bit GGUF (`986 MB`) and serve locally via `llama.cpp` |
| Dataset | 2,684 items: templated alerts across 11 formats + 16 Loghub systems, with unseen formats/systems held strictly in test and all 133 real test labels hand-checked ([ADR 0009](adr/0009-sift-data-training-and-benchmark.md)) | Prevents train/test leakage and quantifies real generalization gaps on unseen systems |
| Training loop | Plain PyTorch + PEFT LoRA (`r8` and `r32` on attention + MLP projections): answer-only loss masking, length bucketing, gradient accumulation, bf16/fp16 mixed precision, gradient checkpointing, cosine LR, periodic eval hooks | Keeps training mechanics explicit and auditable; runs on a single rented RTX 4090 (~8 min/adapter) |
| Baselines & serving | Scored against rules/regex, base few-shot, constrained decoding, and Gemini Flash; merged and quantized to `Q4_K_M` GGUF for optional `llama-server` deployment behind the Gateway ([ADR 0010](adr/0010-sift-in-the-alert-path.md)) | Demonstrates where a fine-tuned SLM achieves accuracy comparable to a frontier model at ~21x lower cost—and where unseen logs still favor the frontier model |

### 5. Gateway — Serving proxy, caching, rate limits, and failover

| Component | Implementation | Rationale |
|---|---|---|
| Proxy | Async FastAPI + `httpx` OpenAI-compatible `/v1/chat/completions` with SSE streaming pass-through ([ADR 0007](adr/0007-gateway-design.md)) | Full control over routing, caching, rate limiting, connection lifecycle, and W3C trace propagation |
| Routing & resilience | Logical route chains, complexity routing (`auto`), per-backend circuit breakers, and pre-first-token streaming failover | Isolates upstream outages (`0%` failover errors when vLLM is killed mid-stream) |
| Semantic cache | Exact hash + `bge-small` cosine similarity (`0.92` calibrated threshold) in memory or shared Redis; bypassed for multi-turn agent loops and `sift` | Cuts repeat latency (`2.01 s → 1.4 ms`) without breaking stateful multi-step agents |
| Rate limiting | Per-client token-bucket limits (worst-case reservation + post-completion settlement) via atomic Redis Lua scripts | Enforces consistent token budgets across multiple Gateway replicas |
| Load testing | Saturation sweeps against vLLM on an NVIDIA A40 (`1 → 256` users) and `k6` cluster capacity tests on Kubernetes | Surfaces real production bottlenecks (single-process saturation, `httpx` stream TLS drop, `kube-proxy` keep-alive pinning) |

### 6. Kubernetes deployment (`kind` + Helm)

Deployed via a single Helm chart (`deploy/helm/pagerless`) onto a local `kind` cluster ([deploy/k8s/README.md](../deploy/k8s/README.md), [ADR 0012](adr/0012-kubernetes-layer.md)):

- **Autoscaling:** Gateway HPA (`1 → 4` replicas on CPU) with Redis-backed rate limits, `preStop` graceful draining, and `max_requests_per_connection` keep-alive recycling (`3.9x` throughput scaling in `k6`: `97 → 387 req/s`).
- **Least-privilege RBAC:** Triage runs with a namespace-scoped read-only `Role` (`pods`, `pods/log`, `events` in `pagerless-sandbox` only, verified by 14 `kubectl auth can-i` checks); all other pods disable service-account token automounting.
- **Resource bounds:** Models stay external (Gemini API / local `llama.cpp`), Copilot serves BM25 in-cluster (~150 MiB), and the full node runs in ~1.1 GiB idle.

## Architecture Decision Records

| ADR | Topic |
|---|---|
| [0001](adr/0001-monorepo-and-shared-contracts.md) | Monorepo with shared contracts in `pagerless-core` |
| [0002](adr/0002-corpus-sources-and-licensing.md) | Real, openly licensed corpus pinned to source commits |
| [0003](adr/0003-copilot-retrieval-stack.md) | Copilot retrieval stack (BM25 + dense + RRF + MiniLM) |
| [0004](adr/0004-bench-golden-set-and-gate.md) | Bench golden set, metrics, and CI gate |
| [0005](adr/0005-triage-tools-and-live-demo.md) | Triage read-only MCP tools and live demo |
| [0006](adr/0006-provider-routing-and-gemini.md) | Provider routing and Gemini execution |
| [0007](adr/0007-gateway-design.md) | Gateway design (routing, cache, rate limits, circuit breakers) |
| [0008](adr/0008-triage-agent-loop.md) | Triage LangGraph agent loop, approval, and injection defense |
| [0009](adr/0009-sift-data-training-and-benchmark.md) | Sift dataset, plain PyTorch LoRA loop, and benchmark |
| [0010](adr/0010-sift-in-the-alert-path.md) | Sift in the alert path via `llama.cpp` |
| [0011](adr/0011-alert-grouping.md) | Sift-backed alert grouping before paid Triage runs |
| [0012](adr/0012-kubernetes-layer.md) | Kubernetes layer (`kind`, Helm, HPA, read-only RBAC) |
| [0013](adr/0013-tracing-and-dashboards.md) | OpenTelemetry tracing, Phoenix/Jaeger, and Grafana dashboards |
| [0014](adr/0014-durable-action-execution.md) | Durable execution of approved actions (Postgres sagas, not Temporal) |
