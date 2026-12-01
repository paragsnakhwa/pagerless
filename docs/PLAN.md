# Pagerless — Design and Build Plan

Source of truth for scope, specs and timeline. Merged from the [system design doc](https://claude.ai/artifact/GjVQm63vwEhUW9bEKeZ4qT) and later decisions (LangGraph for Triage, multi-agent as a stretch, a Kubernetes layer as a stretch, start applying early). Updated 2026-11-28 for an M1 Mac with 8 GB and a 4-week schedule.

## Summary

Pagerless is one incident-response platform built as five services that share one model gateway, one eval harness and one trace store.

The edge doesn't come from using RAG, agents or LoRA; most candidates list those. It comes from three things this design forces:

1. **Every component is measured against a baseline** (BM25 vs hybrid, frontier vs fine-tune, cache on vs off), and regressions fail CI.
2. **The parts are wired together like a real platform:** all model calls go through the Gateway, all traces land in one place, and Bench scores everything.
3. **Safety and cost are designed in:** read-only tools, human approval for actions, per-request budgets, cited answers or a refusal.

## Architecture and data flow

The Gateway is the spine: no service talks to a model directly, so routing, caching, cost limits and tracing happen in one place, and Bench can swap any model by changing one config.

```mermaid
flowchart TB
  subgraph IP["Incident path"]
    A["Alert<br/>raw logs, JSON"] --> S["Sift<br/>LoRA to Incident"] --> T["Triage agent<br/>LangGraph"]
    T <--> M["MCP tools<br/>5, read-only"]
    T -- "proposes, waits for approval" --> E["Engineer<br/>approves action"]
  end
  subgraph RAG["Copilot: RAG pipeline"]
    C1["Corpus<br/>pinned docs"] --> C2["Chunk<br/>by heading"] --> C3["Retrieve<br/>BM25 + dense"] --> C4["Fuse<br/>RRF, top 30"] --> C5["Rerank<br/>keep top 5"] --> C6["Answer<br/>cited, or none"]
  end
  M -- "search_runbooks" --> RAG
  subgraph GW["Gateway: one OpenAI-style endpoint, logical model names"]
    G1["routing"] ~~~ G2["semantic cache"] ~~~ G3["token rate limits"] ~~~ G4["fallback"]
  end
  IP -- "model calls" --> GW
  RAG -- "model calls" --> GW
  subgraph MD["Models"]
    F["Frontier API<br/>answers and judge"] ~~~ L["Local on the Mac<br/>1.5B + Sift adapter"] ~~~ V["vLLM, rented GPU<br/>load test only"] ~~~ X["Embed + rerank<br/>bge-small, MiniLM"]
  end
  GW --> MD
  subgraph BN["Bench: evals and observability"]
    B1["Golden set<br/>50 graded Qs"] --> B2["Runners<br/>each service"] --> B3["Metrics<br/>recall, nDCG"] --> B4["LLM judge<br/>kappa-checked"] --> B5["CI gate<br/>fails on a drop"]
    B6["Telemetry: one OTel trace per incident, viewed in Jaeger or Phoenix; Grafana for latency and cost"]
  end
  subgraph K8S["Stretch: kind cluster with Helm"]
    K1["Copilot API"] ~~~ K2["Triage MCP server"] ~~~ K3["Gateway + HPA"] ~~~ K4["OTel collector"]
  end
  K8S -. runs .- GW
  BN -. scores .-> IP
  BN -. scores .-> RAG
```

**Incident path (the interview demo):**
1. An alert arrives (Alertmanager-style JSON or raw log lines). Sift turns it into a typed `Incident`: service, severity, symptom, error signature, suspected component.
2. Triage investigates with read-only MCP tools (metrics, logs, recent deploys, pod state). One tool, `search_runbooks`, calls Copilot.
3. Copilot returns a cited answer from runbooks and postmortems, or says it doesn't know.
4. Triage proposes a diagnosis and next actions. Anything beyond reading needs the engineer's approval and is only simulated.

**Shared planes:**
- **Gateway:** one OpenAI-compatible endpoint (`/v1/chat/completions`, `/v1/embeddings`, `/v1/rerank`). A route table maps logical names (`sift`, `triage-planner`, `copilot-answer`, `judge`) to backends, with a fallback chain.
- **Bench:** runs golden sets against each service through the same Gateway and writes a results table and a CI verdict. Eval traffic and live traffic look identical.
- **Telemetry:** OpenTelemetry spans with GenAI attributes (model, tokens, cost). One trace covers alert to approval (see "End-to-end tracing" below).

**Build order:** Copilot and Bench (weeks 1–2), Triage on top of Copilot (weeks 2–3), thin Gateway and Sift data (week 3), Sift training, cache, load test and polish (week 4). Kubernetes as a stretch after the MVP gate. Until the Gateway exists, services use the `ModelClient` interface in `core`.

## Live demo (week 3, part of Triage)

The interview demo runs a real alert end to end, not a canned script. Kept light for 8 GB: three small containers plus Pagerless, with API models.

1. **Demo service:** a small fake checkout API (FastAPI) exposing Prometheus metrics, with a Postgres-like connection pool it can exhaust.
2. **Prometheus** scrapes it; **alert rules** fire on p95 latency, error rate and pool saturation.
3. **Fault injection:** a script that injects latency, exhausts the DB pool, or ships a bad config (a "deploy" recorded for `list_recent_deploys`).
4. **Alertmanager** sends a webhook to a Pagerless endpoint (`POST /alerts`).
5. The endpoint runs **Sift** (alert to `Incident`), then the **Triage agent** with its tools and Copilot, then shows the **proposal and the approval prompt** on screen. Approved actions are simulated.
6. **Replay mode:** `pagerless-demo replay <alert.json>` posts a recorded Alertmanager payload, so the demo works even if the live stack misbehaves. Recorded alerts double as Bench scenarios.

Live mode reads real Prometheus metrics for this one service; the deterministic simulator stays the backend Bench scores.

## End-to-end tracing

One OpenTelemetry trace per incident, so a single incident can be followed through every step.

| Span | Attributes |
|---|---|
| `alert.webhook` (root) | alert name, fingerprint, incident id |
| `sift.parse` | model, tokens, cost, valid JSON |
| `triage.step` (one per agent step) | step number, decision, budget left |
| `triage.tool.<name>` (one per tool call) | tool, arguments, result size |
| `copilot.retrieve` / `copilot.rerank` / `copilot.answer` | top-k doc ids, scores, citations, abstained |
| `gateway.request` (every model call) | logical model, backend chosen, cache hit, input/output tokens, cost, latency |
| `triage.approval` | proposed action, approved or rejected, wait time |

- Attributes follow the OTel GenAI semantic conventions (`gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`), plus `cost_usd`.
- The incident id is propagated as trace context through the webhook, the MCP server and the Gateway, so spans from separate processes join one trace.
- **Viewer:** Arize Phoenix (decided in ADR 0006), which reads OTLP spans and shows tokens, model and retrieved documents per LLM call; Jaeger stays as a fallback behind the same collector.
- **Grafana:** one dashboard fed by Prometheus (already running for the demo): incidents, p50/p95 latency per stage, tokens and $ per incident, cache hit rate.
- Bench runs emit the same spans, so eval traffic and live traffic look identical.

## Repo layout

```
pagerless/
  packages/
    core/        # Incident, Chunk, Citation schemas (Pydantic), ModelClient, tracing, config
    copilot/     # ingest, index, retrieve, answer; CLI + FastAPI
    bench/       # golden sets, metrics, judge, gate, runners per service
    triage/      # MCP server, simulator, LangGraph agent, scenarios
    sift/        # data gen, training scripts, eval, adapter export
    gateway/     # FastAPI proxy, router, cache, limiter, load tests
  corpus/        # pinned runbooks + postmortems, manifest with content hashes
  deploy/        # docker-compose (demo service, Prometheus, Alertmanager, Jaeger/Phoenix, Redis, Grafana); helm/ and kind/ as a stretch
  docs/          # PLAN.md, ADRs, write-ups
```

## Component specs

### 1. Copilot — RAG over runbooks and postmortems

An on-call engineer pastes an alert or asks a question and gets a short answer where every claim cites a runbook section, or an explicit "not in the docs".

| Decision | Pick | Why |
|---|---|---|
| Corpus | 18 real, openly licensed runbooks (Prometheus Operator, GitLab.com: k8s, Postgres, PgBouncer, Redis, Sidekiq) + 100–200 public postmortems (Wikitech, mybinder.org, Rust, Matrix.org); ids `runbook-<system>-<topic>`, `pm-<org>-<topic>-<yyyy-mm>`; pinned to source commits; content-hash manifest (ADR 0002) | Real pages a reviewer can open; a pinned corpus makes metrics reproducible. Timebox 1 day |
| Chunking | Heading-aware; prefix each chunk with doc title and section path | Citations point to a section a human can open |
| Lexical | BM25 in process (`bm25s`) | No server; fast enough for a few thousand chunks |
| Dense | bge-small-class embeddings; LanceDB embedded (no server) | Fits 8 GB; bge-base as an ablation in cloud sessions |
| Fusion | Reciprocal Rank Fusion in our own code | Explicit, unit-tested, explainable on a whiteboard |
| Rerank | MiniLM cross-encoder on top 30, keep 5 (bge-reranker-base as an ablation) | Biggest quality gain per millisecond; measured on and off |
| Generation | Via `ModelClient`: frontier for reported numbers, local 1.5B–3B via Ollama as the cheap option | Swap models without code changes |
| Grounding | Must cite `[doc-id#section]`; post-check drops citations not in the retrieved set; abstain below a rerank-score threshold | A confident wrong answer at 3 AM is the worst failure |

**Results table:** config · recall@5 · MRR · nDCG@10 · faithfulness · citation accuracy · abstention rate · p95 latency · $/query. Rows: BM25, dense, hybrid RRF, hybrid + rerank.

### 2. Bench — evaluation and observability

Answers one question on every change: did quality get worse, and what did it cost?

| Decision | Pick | Why |
|---|---|---|
| Golden set | 50 graded Copilot items first, growing to 80 (20 runbook lookup, 20 postmortem fact, 16 symptom→cause, 12 multi-hop, 12 unanswerable), doc-level ids, provenance per item, 20% held out | Graded relevance enables nDCG; unanswerables measure abstention. Ship 50 first if short on time |
| Retrieval metrics | recall@k, MRR, nDCG@k at document level | Deterministic, free, localize regressions |
| Judge | Claim-level faithfulness, citation accuracy, 1–5 correctness, abstention. Frontier judge for reported numbers, local judge for per-PR CI | Reproducible; explains why a score moved |
| Judge trust | Hand-label 25 answers, report Cohen's kappa | Few candidates validate their judge |
| CI gate | Absolute floor + max drop vs a committed baseline; retrieval on every PR, judge on a label or nightly; thresholds at 2–3× run-to-run spread | Cost-aware |
| Tracing | One OTel trace per incident, GenAI conventions → Jaeger or Phoenix; one Grafana dashboard for latency and cost (see End-to-end tracing) | Open source, local, same spans for eval and live traffic |
| Extensions | Triage: 15 scenarios (30 as a stretch) scored on root cause and trajectory. Sift: field-level JSON scoring. Gateway: cache false-hit rate, routing quality | One harness, one format, one gate |

**Results table:** judge–human kappa, judge cost per full run, wall time, run-to-run spread per metric, one real regression it blocked.

### 3. Triage — MCP tools and an ops agent with human approval

Given an `Incident`, the agent investigates with read-only tools, proposes a root cause and next steps, and asks a human before anything that would change state.

| Decision | Pick | Why |
|---|---|---|
| Tool server | MCP server (official Python SDK): `query_metrics`, `search_logs`, `list_recent_deploys`, `get_pod_status`, `search_runbooks` | Any MCP client (Claude Desktop, an IDE) can use the tools: a good demo |
| Infra backend | Deterministic simulator fed by scenario files (metrics, logs, deploys, pod states) — this is what Bench scores. **Live demo mode** (week 3): real Prometheus metrics from the demo service, see Live demo. Kubernetes live mode is part of the stretch | Repeatable, known root causes; the live demo shows it works on a real alert |
| Agent | **LangGraph** graph: plan → act → observe, step and token budgets, checkpoints, `interrupt()` for approval | Appears in AI-engineer postings; the graph stays small enough to explain every node |
| Safety | Read-only allowlist enforced in the server (no write tools exist); action proposals as typed objects; approval in the CLI; approved actions only simulated | Guardrails in code, not prompts |
| Untrusted input | Log/alert text wrapped and labeled as data; red-team set of logs with injected instructions | Logs are attacker-controllable |
| Multi-agent (stretch, after Dec 24) | Orchestrator + parallel metrics / logs / changes subagents; subagents on a cheap model, orchestrator on a strong one via the Gateway; **single- vs multi-agent comparison** on the same scenarios | Only if the 4 weeks land; the comparison is the valuable part |

**Results table:** scenarios (15, 30 as a stretch) · root-cause accuracy · correct runbook cited · mean tool calls and steps · wasted calls · $ and seconds per incident · injection attempts blocked (target 100%) · unsafe actions executed (target 0).

### 4. Sift — LoRA fine-tune for alert/log → JSON

| Decision | Pick | Why |
|---|---|---|
| Base model | Qwen2.5 0.5B or 1.5B Instruct class, so it serves on an 8 GB Mac | "Small and specialized beats big and general on a narrow task" |
| Data | 2k–3k examples: templated synthetic alerts + Loghub logs, labeled by a frontier model; 300 hand-checked held-out items never generated by the labeler | Label quality is the real work |
| Training | Plain PyTorch training loop (PEFT only for the LoRA layers): mixed precision, gradient checkpointing, checkpoint save/resume, eval hooks on the held-out set. Runs on a rented GPU or Colab T4 for 2–4 h; export GGUF for llama.cpp on the Mac. About half a day more than a high-level trainer | Shows you understand the loop a trainer hides; 8 GB is too tight to train locally |
| Output control | Compare fine-tune alone, fine-tune + JSON-schema constrained decoding, base + few-shot | Constrained decoding is the cheaper alternative; measure both |
| Rules baseline | A regex/rules parser for the formats we know (Alertmanager labels, common log lines), scored on the same held-out set. About half a day | Rules for known formats, Sift for the long tail: the table shows where rules stop working (new formats, free-text logs, inferred fields like suspected component) |
| Ablations | LoRA rank 8 vs 32; data-size curve 500 / 1k / 2k only if time allows | Shows when more data stops helping |

**Results table:** model · valid JSON % · field-level F1 · exact match % · p50/p95 latency · $ per 1k alerts. Rows: rules/regex, base few-shot, base + constrained, LoRA, LoRA + constrained, frontier prompted. Scores split by known vs unseen formats.

### 5. Gateway — serving, routing, caching and limits

| Decision | Pick | Why |
|---|---|---|
| Gateway | Own FastAPI + async httpx, streaming pass-through (mention LiteLLM as the off-the-shelf alternative) | Building it is the signal |
| Serving | llama.cpp on the Mac day to day (1.5B + Sift adapter); vLLM on a rented NVIDIA GPU for the load-test day, behind the same API | The Gateway hides the difference |
| Routing | Route table by logical name; fallback chain (local → frontier) on timeout or error; circuit breaker | Resilience patterns from backend engineering |
| Semantic cache | Embed prompt, neighbor lookup above a threshold, keyed by model + system-prompt hash, TTL; Redis | Cuts cost; false-hit rate measured with Bench |
| Rate limiting | Token bucket per client in Redis, counted in tokens, plus a per-request cost budget | Cost scales with tokens, not requests |
| Load testing | Locust or k6 against vLLM and llama.cpp, cache on and off | Saturation curves are what ML-infra interviews ask about |

**Results table:** backend/config · throughput (tokens/s, req/s) · TTFT p50/p95 · latency p99 · error rate at saturation · cache hit rate · cache false-hit rate · $ saved by cache · failover time when a backend is killed.

## Kubernetes layer (stretch, after the Dec 18 MVP gate)

Decided 2026-11-29: a stretch goal of about 2 days. It starts after the MVP gate only if week 4 is on track; otherwise it moves after Dec 24. Dockerfiles and image builds are in from week 1 either way.

- In the 4 weeks: a multi-stage Dockerfile per service as it appears; GitHub Actions builds and pushes to GHCR
- Stretch: local **kind** cluster with **Helm charts** for the Copilot API, the Triage MCP server, the Gateway and the OTel collector; liveness and readiness probes; resource requests and limits
- Stretch: **HPA on the Gateway**, plus a load test against the cluster; the Gateway results table gets scaling rows (replicas, req/s, p95 latency as it scales)
- Stretch: **read-only kubectl tools in Triage** (pods, events, logs), scoped by RBAC to a `pagerless-sandbox` namespace. They are the live backends for `get_pod_status` and `search_logs`, plus one new `get_events` tool (6 tools total)
- 8 GB note: models stay outside the cluster (Ollama on the host, frontier API); pods get small limits; stop other Docker services while kind runs
- Out of scope: managed cloud clusters, ArgoCD, GPU nodes in Kubernetes, kube-prometheus-stack

## Cross-cutting conventions

- uv workspaces, Python 3.12, Ruff, mypy strict on `core`, pytest with a `slow` marker
- Contracts first: `Incident`, `Chunk`, `Citation`, `AnswerWithCitations` and `ModelClient` written in week 1
- CI: lint, types, unit tests and retrieval metrics on every PR using a cached index (no model downloads); judge and slow tests on a label or nightly
- One short ADR per major choice (vector store, judge model, serving backend, agent framework)
- Every README ends with its results table, a reproduce command and the hardware used

## Hardware and where things run

Confirmed: M1 Mac, 8 GB RAM, no NVIDIA GPU. Cloud sessions can download from Hugging Face. 8 GB is the binding constraint.

| Work | Where |
|---|---|
| Embeddings (bge-small), reranker (MiniLM) | Mac or cloud, CPU is fine |
| Vector store | LanceDB in process |
| Local generator | 1.5B–3B at 4-bit via Ollama / llama.cpp on the Mac |
| Index builds, judge runs, ablations | Cloud sessions |
| Code, unit tests, retrieval CI | Cloud sessions / GitHub Actions with fixtures and a cached index |
| Sift LoRA | Rented GPU or Colab T4, 2–4 h |
| vLLM load test | Rented L4/A10-class GPU for half a day |
| Frontier model (judge, labeling, comparisons) | API |

Rule: never run Docker services, a local LLM and an index build at the same time on the Mac.

Budget (approved): about $20–40 of GPU time and $20–50 of API calls.

## Timeline, effort and exit criteria

Four weeks from Mon 2026-11-30. MVP gate Fri 2026-12-18; full finish Thu 2026-12-24. Parag is working through Christmas week.

Effort: roughly 100–110 hours with Claude Code, so about **27 hours a week** for 4 weeks. Cloud sessions run in parallel (Sift data generation during week 3) to make this fit.

A week is done when its line is true, not when its code exists:

- **Week 1 (Nov 30):** monorepo, CI and `core` contracts merged; Dockerfiles as services appear; corpus pinned (15–20 runbooks, 100+ postmortems); BM25, dense, RRF and rerank; 50-item golden set; recall@5, MRR and nDCG@10 for all four retrieval configs.
- **Week 2 (Dec 7):** cited answers with abstention; judge with kappa on 25 labels; CI gate blocking a deliberate regression; Copilot results table; Triage MCP server with 5 tools on the simulator. Resume bullet 1. **Start applying** (RAG + evals are demoable).
- **Week 3 (Dec 14):** LangGraph Triage agent with budgets and approval; 15 scenarios + 10 injection cases scored by Bench; thin Gateway (routing, fallback, token rate limit) in front of Copilot and Triage; **live demo** (demo service, Prometheus, Alertmanager webhook, fault injection, replay mode); Sift dataset generated and hand-checked in the background. **MVP gate Dec 18.** Resume bullet 2.
- **Week 4 (Dec 21):** one Sift LoRA run + rank ablation + rules, constrained-decoding and frontier comparison; semantic cache with false-hit rate; half-day vLLM load test; Sift served through the Gateway into Triage; one OTel trace per incident from webhook to approval, viewed in Jaeger or Phoenix, plus one Grafana dashboard; READMEs, write-ups, 3-minute demo.

**Stretch:** Kubernetes layer (about 2 days, after the MVP gate if week 4 is on track, else after Dec 24); after Dec 24: multi-agent Triage comparison, 80 golden items, 30 scenarios, data-size curve, more Grafana dashboards.

**MVP cut:** if week 4 slips, ship 1 + 2 + 3 with the thin Gateway and full results tables by Dec 18; Sift and the load test follow.

## Scope risks

| Risk | Mitigation |
|---|---|
| 27 h/week is a lot | MVP by Dec 18 is the real deadline; week 4 has lean definitions; stretch list is explicit |
| Corpus takes longer than planned | Timebox 1 day; curate real licensed runbooks instead of drafting (ADR 0002) |
| 8 GB Mac runs out of memory | One heavy process at a time; heavy jobs in cloud sessions |
| Golden set and judge calibration eat week 2 | 50 items, 25 labels; grow later |
| Simulator grows into a fake cloud | Scenario files only; 5 tools, no more |
| Live demo eats week 3 | One demo service, three faults, replay mode first; about 1.5 days |
| Noisy Sift labels | Hand-check the held-out items; report label-error rate |
| GPU/vLLM friction | Prepare scripts with llama.cpp first; rent the GPU only when ready |
| Gold-plating | Not in scope: a web UI beyond a minimal page, real infra writes, cloud clusters, more than 5 tools (6 with the Kubernetes stretch). Kubernetes only after the MVP gate; multi-agent only after Dec 24 |

## Decisions log

- 2026-11-28: M1 8 GB, no NVIDIA GPU; Hugging Face allowed in cloud sessions; ~$40–90 spend OK; 4 weeks from Nov 30, working Christmas week; monorepo `paragsnakhwa/pagerless`; Kubernetes layer is a stretch after Dec 24.
- 2026-11-29: Sift trains with a plain PyTorch loop; Kubernetes stretch moves up to after the MVP gate (about 2 days) with Helm, probes, HPA, a cluster load test and read-only kubectl tools in Triage.
- 2026-11-30: live demo (demo service, Prometheus, Alertmanager webhook, fault injection, replay) added to week 3; one OTel trace per incident with Jaeger or Phoenix, and one Grafana dashboard, in week 4.
- 2026-11-30: Sift is compared against a rules/regex parser baseline ("rules for known formats, Sift for the long tail").
- 2026-11-28: corpus uses real, openly licensed runbooks instead of LLM-drafted ones (ADR 0002).
- 2026-11-30: Bench golden set v1 (80 items, LLM-drafted, pending human review); CI gates on BM25 only; judge and answers via `AnthropicModelClient`, default `claude-opus-5-5` (ADR 0004).
- 2026-11-30: first judged Copilot run (80 items; answers `gemini-3.1-flash-lite`, judge `gemini-3.5-flash`, served as `gemini-3.6-flash`). Free tier allows 20 judge requests a day, so the run was finished on prepaid credit. Abstention threshold moves from -2.0 to -4.0 (same 10/12 unanswerable stopped by the gate, none of 68 answerable lost; the model refuses all 12 by itself). Kappa still pending.
- 2026-12-01: Triage agent built (ADR 0008): JSON-step LangGraph loop, code guard on proposals, 8 scenarios + 10 injection cases, scored by `bench triage`; Gateway skips the semantic cache for multi-turn requests.
- 2026-12-01: Triage grows to the plan's 15 scenarios; hybrid + rerank in `search_runbooks` did not beat BM25 on runbook citations (47% vs 49%), because the misses are scenarios with no matching runbook in the corpus; BM25 stays the default.
- 2026-11-30: tracing pulled forward from week 4 for Copilot: Phoenix is the primary viewer, Jaeger the fallback, one OTel Collector in front, Grafana dashboard from span-derived metrics (ADR 0006). Sift, Triage, Gateway and approval spans attach as those parts land.

## Resume bullets

Fill in with real numbers as each component ships.

- Copilot (draft; Gemini answers, same-vendor judge): Built a hybrid RAG service over 155 real runbooks and postmortems (BM25 + dense embeddings, rank fusion, cross-encoder rerank, cited answers or abstention); reranking raised MRR from 0.94 to 0.98 and nDCG@10 from 0.93 to 0.96 over keyword search on an 80-question golden set, and on a judged run (answers `gemini-3.1-flash-lite`, judge `gemini-3.5-flash`) 98.5% of cited claims were supported, the service refused all 12 out-of-scope questions and wrongly refused 2 of 68, at $0.0008 per query.
- Bench (draft; judge–human kappa 0.10 on 1–5, labels near-all 5s): Built an evaluation harness with an 80-item graded golden set, retrieval metrics with bootstrap confidence intervals, a claim-level LLM judge and a CI regression gate that runs in about 2 seconds with no model downloads and blocks a chunking change that cut recall@5 by 5 points; the judged run of 80 questions makes about 160 model calls and costs about $0.56 of judge tokens at list price, and a quota stop resumes from a per-item checkpoint instead of restarting; checked against 25 hand-labelled answers, the judge matched my correctness score within one point on 21 and abstention on 24, but was only stricter, never more lenient (kappa 0.10 on a 1-5 scale; labels were near all 5s, so a harder batch is next).
- Triage (draft; Gemini planner, own scenarios): Built an incident-triage agent (LangGraph, 5 read-only MCP tools, runbook search through the RAG service, human approval via `interrupt()`, model calls through the LLM gateway, one OpenTelemetry trace per alert); on 15 simulated incidents it named the root cause in 93% of 45 runs at $0.02 per incident, 0 of 30 prompt-injection attempts reached the approval prompt and no unsafe action ran, and on a live Prometheus/Alertmanager demo it diagnosed 4 of 5 real alerts in about 11 s each.
- Sift: _TBD_
- Gateway (draft; stub-backend numbers, vLLM load test pending): Built an OpenAI-compatible LLM gateway (complexity routing, semantic cache, per-client token-bucket limits, fallback with circuit breaker, OpenTelemetry spans); routing cut cost per 1k requests 40% and the cache a further 37 to 52% with 1.3% false hits at the chosen threshold on 80 real questions, adding 3 ms of overhead; fallback kept errors at 0% through a 18 s backend outage.
- Platform / Kubernetes: _TBD_
