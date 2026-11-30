# ADR 0006: Tracing, trace viewer and dashboards

Status: accepted, 2026-11-30

## Context

The plan asks for one OpenTelemetry trace per incident, from the alert webhook through
Sift, the Triage agent's steps and tool calls, Copilot, every model call and the human
approval, plus one Grafana dashboard for latency, cost and cache hit rate. Only Copilot and
Bench exist today, so the design has to let later parts attach to the same trace without
rework. It has to stay light on an 8 GB Mac, need nothing in CI, and never show a cost it
doesn't know. The plan left the viewer (Jaeger or Phoenix) for this ADR.

## Decision

- **Spans through one helper module** (`pagerless_core.tracing`). `span()` nests through
  OpenTelemetry's context, so a Copilot call made inside a Triage tool span joins that trace
  with no extra plumbing. Across processes, `inject_context()` / `continue_trace()` carry the
  W3C `traceparent` header. Model calls are spans because every service wraps its
  `ModelClient` in `TracedModelClient`; when the Gateway lands, its `gateway.request` span
  becomes a child of that client span.
- **Off by default.** Export starts only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set (the
  standard OTel variable). Tests capture spans in memory; CI runs no collector.
- **Attribute names:** `gen_ai.*` (OTel GenAI conventions) for model and tokens,
  `pagerless.cost_usd` for cost, set only when the price is known. Phoenix reads
  OpenInference names, so spans also carry `openinference.span.kind` and a few duplicates
  (`llm.token_count.*`, `retrieval.documents.*`). Prompt text is not recorded.
- **Phoenix is the primary viewer, Jaeger the fallback.** Phoenix reads plain OTLP and
  shows LLM spans with tokens, model and retrieved documents, which is the AI-specific view
  an interviewer wants to see; Jaeger has a better generic waterfall and is one environment
  variable away (`TRACES_BACKEND`).
- **One OTel Collector in front** (`deploy/otel/collector.yaml`): services send everything
  to `localhost:4318`; the collector forwards traces to Phoenix (or Jaeger) and exposes
  metrics for Prometheus. Swapping a backend is a collector change, not a code change.
- **Metrics derived from spans in process** (`StageMetricsProcessor`): stage latency
  histogram per span name, requests per root span, cost, tokens, and model calls by cache
  hit. Services write spans only. Metrics use delta temporality and the collector's
  `deltatocumulative` processor, because CLI runs are short-lived processes; the collector
  drops `service.instance.id` from metrics so every run adds into one series.
- **Prometheus flags:** `created-timestamp-zero-ingestion` (the first run of a new series
  counts) and `promql-extended-range-selectors` so stat panels use
  `increase(x[$__range] anchored)`: exact counts, not extrapolated ones.
- **Ports bound to 127.0.0.1**, Phoenix auth and its built-in agent assistant off, Grafana
  anonymous: fine for a laptop, not for a shared host.

## Alternatives considered

- **Jaeger only.** Lighter (~100 MB vs ~480 MB) but shows LLM calls as plain spans.
  Kept as the fallback.
- **Collector `spanmetrics` connector** instead of our processor. It gives call counts and
  latency per span, but it can't sum an attribute like cost, so cost would still need code.
  One small processor covers all five metrics and is unit-tested.
- **Grafana Tempo** for traces in Grafana: one more heavy service on 8 GB, and no LLM view.
- **OpenInference auto-instrumentation** (`openinference-instrumentation-anthropic`):
  covers the SDK call but not our retrieval stages, and would trace calls twice once the
  Gateway exists. Our own spans are a few lines per stage.
- **Sending metrics straight to Prometheus' OTLP receiver**: works, but each CLI run would
  still be a separate short series; the collector's delta-to-cumulative step solves that.

## Consequences

- Retrieval spans cost about 0.07 ms each. The measurable slowdown came from the trace
  backend sharing 4 CPU cores with the embedder (hybrid p95 ~30 → 44–74 ms); an empty sink
  instead of Phoenix kept p95 at 32 ms. Benchmarks on the Mac should run with the viewers
  stopped. Numbers: [core README](../../packages/core/README.md#results-what-tracing-costs).
- Grafana needs a 512 MB limit (it was OOM-killed at 256 MB); the full stack is ~0.85 GB.
- Cost per request reads "No priced model calls" until an API key is set, and cache hit
  rate stays at 0% until the Gateway's semantic cache exists. Both are wired now.
- Histogram percentiles in Grafana are estimates from buckets; exact timings are in the
  trace.
