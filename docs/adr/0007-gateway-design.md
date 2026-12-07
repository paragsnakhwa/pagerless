# ADR 0007: Gateway design

Status: accepted, 2026-11-30

## Context

The plan makes the Gateway the one place every model call passes through, so routing,
caching, limits, fallback and cost tracing happen once. No paid API key exists yet: the
default providers are the Gemini free tier (about 20 requests per day per model, 5 to 15 per
minute) and optionally Groq. That rules out a meaningful load test against real providers,
and it makes fallback between providers a real need rather than a demo.

## Decision

- **Own FastAPI service, OpenAI-compatible `/v1/chat/completions`.** Non-streaming for now
  (streaming is rejected with a 400). Clients name a *logical* model (`copilot-answer`,
  `judge`, `triage-planner`, `sift`) or `auto`. `/v1/embeddings` and `/v1/rerank` from the
  plan are not built: nothing calls them through the Gateway yet.
- **Route table = logical name to an ordered chain of backends** (config, or YAML via
  `PAGERLESS_GATEWAY_CONFIG`). Routing by *task* is the table; routing by *complexity* is
  `auto`, a size heuristic (long prompt or long conversation goes to the frontier chain).
  The heuristic's savings are measured; its answer quality is not (needs Bench).
- **Fallback with a circuit breaker per backend.** A retryable failure (429, 5xx, timeout,
  daily quota) moves to the next backend; five consecutive failures open the circuit so dead
  backends cost no waiting; a single probe after a cooldown closes it. A model *refusal*
  is not retried elsewhere (that would shop for a model that complies). Each backend also has
  an optional requests-per-minute bucket, so a free-tier quota is respected before the
  provider says 429.
- **Provider calls reuse the clients from PR #11** (`GeminiModelClient`,
  `AnthropicModelClient`) in a worker thread, built with their own retries and throttle off,
  because the Gateway owns those policies now. Groq, vLLM and llama.cpp share one
  `OpenAICompatBackend`.
- **Semantic cache in process (numpy), not Redis.** Lookup order: exact hash, then cosine
  similarity of bge-small embeddings (the Copilot embedder, imported lazily) above a
  threshold, within a scope of (logical model, system prompt, temperature). Only temperature
  0 is cached by default. The threshold, 0.92, comes from a sweep on 80 real questions with
  80 paraphrases and 80 near-miss questions (README), trading hit rate for false hits.
- **Token-bucket limits per client, counted in tokens**, reserved at the worst case
  (prompt + `max_tokens`) and refunded on completion; plus a per-request worst-case cost cap.
  Client identity is the `x-client-id` header; this is a fairness control, not security.
- **Tracing:** one `gateway.request` span per call (logical model, route decision, backend,
  cache result, tokens, cost, fallbacks tried), with `gateway.cache.lookup` and
  `gateway.backend <name>` children. It joins the caller's trace through `traceparent`.
  `GatewayModelClient` in `core` is the client side.
- **Load test against stubs.** `StubBackend` has settable latency, capacity, price and
  failures. The generator is a small asyncio closed-loop script, not Locust: the experiments
  need failure injection mid-run and per-client results, which were quicker to write than to
  configure. Locust or k6 against vLLM remains the plan for the GPU day.

## Consequences

- One Gateway process holds the cache and the limiter in memory. That is correct for one
  replica and wrong for several: with the Kubernetes stretch (HPA) the cache and the buckets
  must move to Redis. The cache needs vector search there (RediSearch or Redis Stack), so it
  is a design change, not a swap. Initially deferred for the single-process milestone and later
  implemented with shared Redis cache and Lua token buckets for multi-replica Kubernetes HPA.
- `gateway.request` and the client-side `chat <model>` span both carry token counts, so the
  span-derived metrics from ADR 0013 would count a call twice. Fixed: `TracedModelClient` marks
  its span `pagerless.metered_upstream` when the inner client is the Gateway client, and
  `StageMetricsProcessor` skips tokens, cost and call count for marked spans. The Gateway's
  span is the one counted (it knows the real backend and cache result). If the Gateway
  exports no telemetry, those calls do not appear in the dashboards.
- Cache false hits are possible by design. The hazard to watch is a long retrieved context
  shared by two different questions inside one prompt.
- Setting `PAGERLESS_GATEWAY_URL` makes `default_client()` (Bench) and `copilot ask` use
  `GatewayModelClient`; without it they call the providers directly as before.
