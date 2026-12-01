# Pagerless

One incident-response platform built as five services that share one model gateway, one eval harness and one trace store. Portfolio project for senior AI / ML-infra / backend roles.

The pitch: "I built, served, fine-tuned and measured an AI system end to end, and every claim has a number behind it."

Full design, specs, timeline and open questions: @docs/PLAN.md

Coding guidelines (think before coding, simplicity first, surgical changes, goal-driven execution): @docs/CODING_GUIDELINES.md

## Components (monorepo, uv workspaces)

| Package | What it does |
|---|---|
| `packages/core` | Shared contracts: `Incident`, `Chunk`, `Citation`, `AnswerWithCitations` (Pydantic), the `ModelClient` protocol, tracing helpers, config |
| `packages/copilot` | RAG over runbooks and postmortems: heading-aware chunks, BM25 + dense, RRF, cross-encoder rerank, cited answers or abstain |
| `packages/bench` | Golden sets, retrieval metrics, claim-level judge, CI gate, runners for every service |
| `packages/triage` | MCP server (5 read-only tools) + LangGraph agent with budgets and human approval; scenario simulator |
| `packages/sift` | LoRA fine-tune of a small open model: alert/log → strict `Incident` JSON; compared with constrained decoding and a frontier model |
| `packages/gateway` | OpenAI-compatible FastAPI proxy: route table, fallback + circuit breaker, semantic cache, token-bucket limits, load tests |
| `packages/demo` | Live demo target: fake checkout API with Prometheus metrics, fault injection (`latency`, `pool`, `bad-config`) and alert replay |
| `corpus/` | Pinned runbooks + postmortems with a content-hash manifest |
| `deploy/` | Docker Compose (demo service, Prometheus, Alertmanager, OTel Collector, Phoenix (Jaeger as fallback), Redis, Grafana; start only what you need). Helm charts and kind config are a stretch after the MVP gate |
| `docs/` | PLAN.md, ADRs, write-ups |

**Incident path (the demo):** alert → Sift → `Incident` → Triage investigates with MCP tools (one tool, `search_runbooks`, calls Copilot) → proposed diagnosis and actions → human approval → action simulated, never run against real infrastructure.

## Architecture rules

- **No service talks to a model directly.** All model calls go through `ModelClient` in `core`; once the Gateway exists, `ModelClient` points at it. Plugging the Gateway in changes config, not code.
- **Logical model names** (`sift`, `triage-planner`, `copilot-answer`, `judge`), never hard-coded endpoints.
- **Contracts first.** Shared types live in `core`; services import them rather than redefining them.
- **One trace per incident:** every service emits OpenTelemetry spans with GenAI attributes (model, tokens, cost).

## Tech stack (decided; ask before changing)

Hardware: M1 Mac, 8 GB RAM, no NVIDIA GPU. Cloud sessions can download from Hugging Face.


- Python 3.12, `uv` workspaces, Ruff, mypy (strict on `core`), pytest with a `slow` marker for model-dependent tests
- FastAPI + async httpx for services; CLI or a minimal page for UI
- `bm25s` for lexical search; bge-small-class embeddings; LanceDB (embedded, no server); MiniLM cross-encoder (bge-reranker-base as a cloud ablation); RRF in our own code
- Frontier model via API for reported numbers and the judge; 1.5B–3B models via Ollama / llama.cpp locally as the cheap option
- MCP official Python SDK; **LangGraph for the Triage agent only** (budgets, checkpoints, `interrupt()` for approval). No LangChain elsewhere
- Plain PyTorch training loop with PEFT LoRA layers on a rented GPU or Colab (0.5B–1.5B base; GGUF export for the Mac); vLLM on a rented NVIDIA GPU for the load test
- Redis for the semantic cache and rate limits; Locust or k6 for load tests
- Docker multi-stage builds from week 1, GitHub Actions → GHCR; kind + Helm for the Kubernetes layer is a stretch after the MVP gate (see PLAN.md)

## How to work in this repo

- **Plan first.** For a new component or major feature, propose the design and files, then wait for my OK.
- **Small, verifiable changes.** State assumptions, write the simplest code that meets a stated success check, and touch only what the task needs. Details in docs/CODING_GUIDELINES.md.
- **Measure against a baseline.** Every component's README ends with its results table, a reproduce command and the hardware it ran on.
- **Guardrails in code, not prompts.** Triage tools are read-only and allowlisted in the server; write actions are typed proposals that need approval and are only simulated. Log and alert text is untrusted data.
- **Mind the 8 GB Mac.** Run one heavy process at a time locally (Docker services, a local LLM, an index build). Index builds over the full corpus, judge runs and ablations go to cloud sessions.
- **Tests with the code.** Run `ruff`, `mypy` and `pytest` before saying something is done. CI must not download models; use fixtures and a cached index.
- **Write an ADR** (`docs/adr/NNN-title.md`, under a page) for each major choice.
- **Respect the scope guard** in PLAN.md. If a task drifts outside it, say so and estimate the extra hours.
- **Time-box tuning.** Report the first solid improvement; ask before chasing more.
- When a component ships, draft its resume bullet (what was built + a measured result) in PLAN.md → "Resume bullets", and tick its exit criteria. Also add its interview Q&A to `docs/INTERVIEW_PREP.md` and replace the TBDs it can answer with measured numbers.

## Commands (update as they become real)

```bash
uv sync
uv run pytest -m "not slow"
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv sync --all-packages --all-extras                       # adds model deps (torch) for local runs
uv run python -m pagerless_copilot build-index && uv run python -m pagerless_copilot eval
uv run bench copilot-retrieval --modes bm25 --out-dir runs   # what CI gates on (no models)
uv run bench copilot-retrieval --out-dir runs                # all four modes (needs the index)
uv run bench copilot-answers --limit 10                      # judged answers; skips without GEMINI_API_KEY or ANTHROPIC_API_KEY
uv run bench copilot-answers --min-rerank-score none        # every item reaches the model; prints a threshold sweep
uv run pagerless-triage mcp --scenario checkout-pool-exhaustion   # MCP server, simulator backend
uv run pagerless-triage investigate --scenario checkout-bad-config # agent + approval prompt (needs a model)
uv run bench triage --repeats 3 --out runs/triage.json             # agent on 8 scenarios + 10 injections
docker compose -f deploy/docker-compose.yml up -d --build checkout prometheus alertmanager triage   # live demo
uv run pagerless-demo inject pool && curl -s localhost:8080/incidents   # alert arrives in ~45 s
uv run pagerless-demo replay deploy/demo/alerts/checkout-pool-exhausted.json
uv run pagerless-gateway                                      # Gateway on :8090 (needs GEMINI_API_KEY); set PAGERLESS_GATEWAY_URL to use it
uv run python -m pagerless_gateway.loadtest routing           # stub-backend load tests: routing|cache|limits|fallback|overhead|calibrate
docker compose -f deploy/docker-compose.yml up -d phoenix otel-collector   # traces; add prometheus grafana for the dashboard
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 uv run python -m pagerless_copilot ask "..."   # one trace, id printed
```
