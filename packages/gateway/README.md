# pagerless-gateway

An OpenAI-compatible proxy that every Pagerless model call goes through. It picks the model
(cheap or frontier), answers repeats from a cache, keeps one client from hogging capacity,
and switches to another provider when one fails. Design choices: [ADR 0007](../../docs/adr/0007-gateway-design.md).

Plain-language glossary:
- **Route table**: a list saying which backends serve each logical name (`copilot-answer`, `judge`), in fallback order.
- **Semantic cache**: reuse an earlier answer when a new question *means* the same thing (compared with embeddings), not only when the text is identical.
- **Token bucket**: each client has a bucket of tokens that refills at a steady rate; a request spends tokens from it, and an empty bucket gets a 429 "slow down".
- **Circuit breaker**: after repeated failures, stop calling a backend for a while instead of waiting on it every time.

## Run it

```bash
export GEMINI_API_KEY=...            # free tier; optional GROQ_API_KEY adds a second provider
uv sync --all-packages --all-extras  # the semantic cache needs bge-small (torch)
uv run pagerless-gateway             # http://127.0.0.1:8090
curl -s localhost:8090/v1/chat/completions -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Why is the pool exhausted?"}]}'
```

`model` is a logical name or `auto`. The response is the OpenAI shape plus a `pagerless`
block (backend, route decision, cache result, cost, fallbacks tried). Services use
`pagerless_core.gateway_client.GatewayModelClient` (set `PAGERLESS_GATEWAY_URL`). Spans
(`gateway.request`, `gateway.cache.lookup`, `gateway.backend <name>`) join the caller's
trace through `traceparent`. `GET /stats` shows counters and breaker states.

Not built: streaming, `/v1/embeddings`, `/v1/rerank`, Redis (cache and limits are in memory,
single replica), vLLM serving.

## Results

**What these numbers are.** Free-tier Gemini allows about 20 requests per model per day, so
a real load test is impossible. The runs below use **stub backends**: fake models with set
latency (cheap 0.8 s, frontier 2.0 s, shorter than real, see smoke test), a real list price per
token (Gemini 3.1 Flash-Lite $0.25/$1.50, Gemini 3.5 Flash $1.50/$9.00 per million tokens)
and an estimated token count. They measure what the Gateway does, not what a provider does.
The cache calibration is real: bge-small on 80 real runbook questions.

### Cache threshold (real embeddings, 80 questions)

Probes were written by a model from the Bench golden questions: a paraphrase (should hit) and a
near-miss on the same topic with a different answer (must not hit). All 80 originals cached.

| Similarity threshold | Paraphrase hit rate | Near-miss false-hit rate |
|---|---|---|
| 0.84 | 91.2% | 17.5% |
| 0.88 | 72.5% | 5.0% |
| 0.90 | 57.5% | 3.7% |
| **0.92 (chosen)** | 47.5% | 1.3% |
| 0.94 | 30.0% | 0.0% |

I chose 0.92 because a wrong cached answer at 3 AM is worse than a miss. 1 false hit in 80 is
too few to be sure: the 95% upper bound is about 7%. Embedding one query takes 13 ms here.
Probes: `loadtest/cache_probes.json` (machine-written, not hand-reviewed).

### Each feature, before and after (stub backends)

| Feature | Setup | Before | After |
|---|---|---|---|
| Complexity routing (`auto`) | 300 requests, 70% short, 30% about 1,500-token prompts | all-frontier: $2.59 per 1k requests, p50 2.2 s | **$1.56 per 1k (-40%)**, p50 0.92 s; 202 cheap, 98 frontier |
| Cache, skewed traffic | 150 requests, a few popular questions, 20% near-misses | off: $0.307 per 1k, p50 895 ms | exact-only: hit rate 50.7%, $0.151; **semantic: 52.0%, $0.147 (-52%)**, p50 20 ms |
| Cache, long-tail traffic | same mix, uniform over 80 questions | off: $0.307 per 1k, p50 895 ms | exact-only: 30.7%, $0.213; **semantic: 36.7%, $0.194 (-37%)** |
| Cache wrong answers | near-misses in the traffic | n/a | 0 of 150 in both shapes (small sample) |
| Cache cost on a miss | bge-small embed + store | 895 ms | about 920 ms (**+25 ms**) |
| Per-client limit | 1 polite + 10 greedy clients, backend serves 4 at once | polite p50 2.4 s, 8 requests done | polite p50 0.90 s, 13 done; greedy cut from 91 served to 66 (1,652 got 429) |
| Fallback, backend down | 16 clients, cheap backend dies for 18 s, failures take 1 s | no fallback: 100% errors | fallback: 0% errors |
| Circuit breaker | same | no breaker: p50 3.2 s during outage, 96 calls hit the dead backend | breaker: p50 2.3 s, 18 calls hit it |
| Gateway overhead | cache off, stub waits 50 ms | 50 ms | p50 53 ms (**+3 ms**), p95 54 ms |

Caveats worth saying out loud:
- Routing saves money only if the cheap model's answers are good enough on short prompts. That
  quality is **not measured**; Bench would need to score `auto` against all-frontier.
- The semantic cache adds only 1 to 6 points over exact-match here, because only 47.5% of
  paraphrases clear the safe threshold. Exact repeats do most of the work.
- Limiter: polite p95 stayed about 2.6 s in both runs. The greedy loop sent 1,718 requests
  (many 429s) at one single-process Gateway, which costs CPU. Real clients should honor `Retry-After`.
- Failover: after the backend came back, traffic returned to it in 1.7 s without the breaker
  and 2.8 s with it (cooldown 5 s, then one probe).
- Cost is at list price. On the free tier the real cost is $0.

### Real smoke test (Gemini 3.1 Flash-Lite, via the Gateway, 4 calls)

| Call | Latency | Cache | Cost |
|---|---|---|---|
| first question | 6,062 ms | miss | $0.00121 |
| exact repeat | 2 ms | hit-exact | $0 |
| paraphrase | 2,636 ms | miss (below 0.92) | $0.00086 |
| different question | 5,170 ms | miss | $0.00152 |

Real calls took 2.6 to 21 s across runs (reasoning tokens, free tier), far slower than the 0.8 s
stub; ratios, not absolute times, carry over. Gemini 3.5 Flash was out of daily quota, so the
frontier route was not called live.

### Reproduce

```bash
uv run python -m pagerless_gateway.loadtest all        # about 25 min; writes results/*.json
uv run python -m pagerless_gateway.loadtest smoke      # needs GEMINI_API_KEY
```

Hardware: 4 vCPU cloud container, 15 GB RAM, no GPU, one run per cell (no repeats, so
differences of a few percent are noise). Not yet run on the M1 Mac or against vLLM.
