# pagerless-core

Shared contracts. Every other package depends on this one and nothing else in the repo.

| module | what |
|---|---|
| `schemas.py` | `Chunk`, `Citation`, `AnswerWithCitations`, `Incident`, doc id rules |
| `model_client.py` | `ModelClient` protocol, `ChatMessage`, `Completion` |
| `anthropic_client.py` | `AnthropicModelClient`: logical names to Claude models, list-price cost |
| `tracing.py` | OpenTelemetry setup, span helpers, `TracedModelClient`, stage metrics (see below) |

Doc ids: `runbook-<system>-<topic>` and `pm-<org>-<yyyy-mm>`. Citations render as
`[doc-id#section]`.

## Tracing

`tracing.py` gives every service the same OpenTelemetry setup, so one request or incident
is one trace no matter how many services it crosses.

| piece | what |
|---|---|
| `span(name, kind, attrs)` | Opens a child of the current span (or starts a trace). Errors are recorded and re-raised. `None` attributes are skipped, so unknown values never appear as fake ones |
| `TracedModelClient` | Wraps any `ModelClient`: each call is a `chat <logical model>` span with `gen_ai.*` model and token attributes and `pagerless.cost_usd` (left out when the price is unknown) |
| `inject_context()` / `continue_trace(headers)` | Carry the W3C `traceparent` header across processes (webhook → MCP server → Gateway) |
| `StageMetricsProcessor` | Turns finished spans into metrics for Grafana: stage latency histogram, requests, cost, tokens, model calls by cache hit |
| `setup_telemetry(service)` / `shutdown_telemetry()` | Export over OTLP/HTTP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; a no-op otherwise |

```
service ──OTLP/HTTP :4318──► OTel Collector ──traces──► Phoenix :6006 (or Jaeger)
                                  └──metrics──► Prometheus :9090 ──► Grafana :3000
```

Spans carry three kinds of attribute names: `gen_ai.*` from the OTel GenAI conventions,
`openinference.span.kind` and a few `llm.*` / `retrieval.documents.*` duplicates so Phoenix
draws LLM and retriever spans natively, and `pagerless.*` for our own fields. Prompt text
is not recorded; only the user's question and the final answer are. Design and
alternatives: [ADR 0006](../../docs/adr/0006-tracing-and-dashboards.md). How to view a
trace: [root README](../../README.md#follow-one-request-end-to-end-tracing).

### Results: what tracing costs

Retrieval latency per query on the 80 golden-set questions, telemetry off vs on (spans
plus stage metrics, exported over OTLP). Two runs each; ranges are the two runs.

| Mode (spans per query) | Off: p50 | On, SDK only: p50 / p95 | On, Phoenix + collector on the same 4 cores: p50 / p95 |
|---|---|---|---|
| BM25 (2) | 0.16 ms | – | 0.30–0.31 ms / – |
| Hybrid (5), 240 queries | 21.5–22.5 ms (p95 28–30) | 21.4–23.8 / 32.3 ms | 23.7–24.0 / 44–74 ms |
| Hybrid + rerank (6) | 1,086–1,093 ms | – | 1,077–1,093 ms |

- **The SDK itself is cheap:** about 0.07 ms per span (BM25: +0.14 ms for 2 spans), and
  invisible next to a 1.1 s rerank or a model call.
- **The cost is the viewer, not the instrumentation.** With Phoenix and the collector
  ingesting on the same 4 vCPUs, hybrid p95 rose from ~30 ms to 44–74 ms, with rare spikes
  up to ~0.8 s, all inside the embedding step. Pointing the exporter at an empty sink
  instead brought p95 back to 32 ms, and limiting torch to 3 threads also removed the
  spikes (p95 28.6 ms): the embedder's thread pool was competing with the trace backend for
  cores. In production the backend runs on other machines; on the Mac, don't benchmark
  latency with Phoenix running.
- **Footprint:** Phoenix ~480 MB, collector ~45 MB, Prometheus ~35 MB, Grafana ~270 MB
  (it needs a 512 MB limit to start).
- Tracing does not change results: `bench copilot-retrieval --modes bm25` with telemetry on
  gives the same recall@5 0.917 / MRR 0.938 / nDCG@10 0.925 as the committed baseline.

Not measured yet: cost per request and cache hit rate on real traffic. Both panels are
wired, but there is no API key in the cloud environment (the stub reports no cost) and the
semantic cache ships in week 4.

Hardware: cloud session, 4 vCPU Intel Xeon @ 2.10 GHz, 15 GB RAM, no GPU; Docker images
`arizephoenix/phoenix:version-22.1.0`, `otel/opentelemetry-collector-contrib:0.166.0`,
`prom/prometheus:v3.16.0`, `grafana/grafana:13.3.2`.
Reproduce: start the stack as in the root README, build the index, then run
`uv run python packages/copilot/eval/tracing_overhead.py` with and without
`OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`.
