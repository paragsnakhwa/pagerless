# Gateway: one front door for every model call

**The problem.** Five services calling models directly means five places to handle cost,
retries, provider outages and greedy clients. Put one gateway in front instead.

**What I built.** An OpenAI-compatible proxy in FastAPI. Services ask for a logical name
(`copilot-answer`, `triage-planner`), and a route table picks the backend. It has a semantic
cache (reuse an answer when a new question means the same thing), per-client token buckets
in Redis (so the limits hold across replicas), streaming with fallback to the next backend
until the first word is sent, and a circuit breaker that stops calling a dead backend.

**What the numbers say.**

Real GPU (vLLM serving Qwen2.5-1.5B on one rented A40, 18 minutes, about $0.18):

| Measure | Result |
|---|---|
| Peak throughput through the Gateway | **38 req/s** (6,800 tokens/s), 0% errors up to 256 users |
| Direct to vLLM | 49 req/s; the single-process Gateway saturates first |
| Added latency up to 64 users | none measurable |
| GPU server killed mid-run | **0% errors**, first fallback answer 3.4 s after the kill |
| Bug found | dropping the stream at `[DONE]` threw away pooled connections: +400 ms to every first token, fixed |

Simulated backends (fake models with real list prices):

| Feature | Effect |
|---|---|
| Route short prompts to the cheap model | −40% cost per 1,000 requests |
| Semantic cache at 0.92 similarity | −37% to −52% cost, 1.3% false hits on near-miss probes |
| Redis-shared limits, 2 replicas | limit holds (315/min vs 627/min without Redis) |

**Is the cheap model good enough to route to?** On all 80 golden questions Flash-Lite
scored 4.19 of 5 vs Flash 4.16, at $0.0007 vs $0.0044 per question (same-vendor judge, so a
sanity check, not proof).

**Honest limits.**
- The routing and cache savings come from simulated backends with list prices, not real traffic.
- The 1.3% false-hit rate is 1 of 80 probes; the 95% upper bound is about 7%.
- vLLM queues instead of failing under load, so today the Gateway falls back only on failure,
  not on slowness. A time-to-first-token budget would fix that.
- One run per cell, no repeats; differences of a few percent are noise.

**What I'd do next.** Run two or more Gateway replicas behind a load balancer (state is
already in Redis), and add overload-based fallback.
