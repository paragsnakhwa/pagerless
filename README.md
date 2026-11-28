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
docker compose -f deploy/docker-compose.yml up jaeger   # only when tracing
```

## Results

Each part's table is filled in as it ships.
