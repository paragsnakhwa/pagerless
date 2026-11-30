# Pagerless

An end-to-end AI platform for on-call and incident response, built as five connected
parts. Every part ends with a results table measured against a baseline.

| Part | What it does | Package |
|---|---|---|
| Copilot | RAG over runbooks and postmortems: hybrid search, rerank, citations, abstention | `packages/copilot` |
| Bench | Golden sets, retrieval metrics, LLM judge, CI regression gates, tracing | `packages/bench` |
| Triage | MCP server with read-only infra tools, ops agent with human approval | `packages/triage` |
| Sift | LoRA fine-tune of a small model: alert or log to `Incident` JSON | `packages/sift` |
| Gateway | OpenAI-compatible gateway: routing, fallback, semantic cache, rate limits | `packages/gateway` |

Shared contracts live in `packages/core`. Design and plan: [docs/PLAN.md](docs/PLAN.md). Working rules for Claude Code: [CLAUDE.md](CLAUDE.md).

## Quickstart

```bash
uv sync
uv run pytest -q          # fast tests; model-backed tests are marked `slow`
uv run ruff check . && uv run mypy
```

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

Without `ANTHROPIC_API_KEY` the answer step uses a stub that calls no model and reports no
cost, so the trace shape is the same and nothing is made up.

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
and [ADR 0006](docs/adr/0006-tracing-and-dashboards.md).

## Results

Each part's table is filled in as it ships.
