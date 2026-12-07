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

`PAGERLESS_SIFT_URL=http://localhost:8091/v1` adds the `sift` route: the fine-tuned Sift
model on a local llama.cpp server, $0, no fallback and never cached (when it fails, Triage
reads the raw alert instead; [ADR 0010](../../docs/adr/0010-sift-in-the-alert-path.md)).

`model` is a logical name or `auto`. The response is the OpenAI shape plus a `pagerless`
block (backend, route decision, cache result, cost, fallbacks tried). Services use
`pagerless_core.gateway_client.GatewayModelClient` (set `PAGERLESS_GATEWAY_URL`). Spans
(`gateway.request`, `gateway.cache.lookup`, `gateway.backend <name>`) join the caller's
trace through `traceparent`. `GET /stats` shows counters and breaker states.

Streaming (`"stream": true`, server-sent events) works with fallback until the first piece
of text is sent. Set `PAGERLESS_REDIS_URL` to share the cache and the token buckets across
replicas; without it they live in process memory. vLLM (or any OpenAI-compatible server) is
one more backend in the route table.

Not built: `/v1/embeddings`, `/v1/rerank`.

## Results

Scaling on Kubernetes (HPA 1 to 4 replicas, connection recycling, `stub_server.py` as the model) is in [deploy/k8s/README.md](../../deploy/k8s/README.md#results): 4 replicas served 387 req/s vs 97 for one (k6, each pod CPU-bound at its 500m limit); autoscaling brought p95 back from 673 to 327 ms.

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
- Routing saves money only if the cheap model's answers are good enough. Bench checked that on
  all 80 golden questions (judge Gemini 3.5 Flash): **Flash-Lite 4.19/5 vs Flash 4.16/5** correctness,
  65 ties, cheap better on 9, frontier on 6; 99.5% vs 100% of claims supported; 2 vs 5 wrong
  refusals of 68 answerable; $0.0007 vs $0.0044 per question; p50 2.3 s vs 3.0 s. `results/routing-quality.json`. Same-vendor judge, so treat it as a sanity check.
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

### Redis and streaming (stub backends)

Two Gateway replicas behind a round-robin balancer, state in each process vs in one shared
Redis (`redis-server` on localhost). Stub backend waits 50 ms.

| Test | In-process memory | Shared Redis |
|---|---|---|
| Cache, 160 skewed exact repeats | hit rate 60.0%, 64 backend calls | **68.8%, 50 calls** (one replica's answer serves the other) |
| Cache lookup latency, hit / miss p50 | 2.7 / 54.6 ms | 3.0 / 57.4 ms (+0.3 to 3 ms) |
| Token limit 30k/min, one greedy client over 2 replicas | 627 requests/min admitted (2x the limit) | **315/min** (the limit holds; 1 replica: 318) |

Streaming, 100 requests to a stub with 200 ms to first token: TTFT p50 204.6 ms through the
Gateway (**+4.6 ms**), 0 errors.

### vLLM on a real GPU (Qwen2.5-1.5B, one A40)

One RunPod A40 (48 GB, $0.59/hour) ran `vllm/vllm-openai:v0.28.0` with
`Qwen/Qwen2.5-1.5B-Instruct`. The load generator and the Gateway ran in a 4 vCPU cloud
container in another region, so every number includes about 180 ms of network to the pod.
Requests are golden-set questions, streamed, up to 256 output tokens (about 180 on average).
Each row is one run. The pod ran 18 minutes in total, about $0.18.

**Saturation sweep** (closed loop: N users, each sends the next request when one finishes):

| Path | Users | req/s | Output tokens/s | TTFT p50 / p95 | Latency p50 / p99 | Errors |
|---|---|---|---|---|---|---|
| Gateway | 1 | 0.69 | 116 | 197 / 570 ms | 1.95 / 2.63 s | 0% |
| Gateway | 16 | 8.2 | 1,463 | 209 / 656 ms | 2.14 / 2.86 s | 0% |
| Gateway | 64 | 26.8 | 4,602 | 520 / 829 ms | 2.67 / 3.17 s | 0% |
| Gateway | 128 | **38.6** | 6,830 | 1.09 / 1.84 s | 3.39 / 4.52 s | 0% |
| Gateway | 256 | 37.1 | 6,658 | 4.69 / 5.54 s | 6.74 / 8.40 s | 0% |
| Direct to vLLM | 16 | 7.7 | 1,490 | 209 / 597 ms | 2.18 / 2.72 s | 0% |
| Direct to vLLM | 64 | 26.2 | 4,967 | 231 / 850 ms | 2.63 / 3.37 s | 0% |
| Direct to vLLM | 128 | 40.1 | 7,622 | 247 / 1,540 ms | 3.35 / 5.07 s | 0% |
| Direct to vLLM | 256 | 49.2 | 9,579 | 329 / 3,210 ms | 5.46 / 9.91 s | 0% |

What it shows:
- Up to 64 users the Gateway costs nothing measurable: the same req/s and latency as going
  straight to vLLM.
- **The Gateway saturates first.** At 128 users it tops out near 38 req/s, while vLLM alone
  keeps climbing to 49 req/s at 256. Past that point requests queue inside the single Python
  process, so time to first token jumps to 4.7 s. The fix is more Gateway replicas (state is
  already in Redis), not a bigger GPU.
- No errors at any level: vLLM's continuous batching queues work instead of rejecting it.
- **A bug the stubs never showed.** The first run had the Gateway adding about 400 ms to
  every first token. The backend stopped reading the stream at `[DONE]`, so httpx threw away
  the connection, and every request paid a new TLS handshake to the pod. Reading to the end
  of the stream fixed it (TTFT p50 at 1 user: 639 ms before, 197 ms after; raw numbers in
  `results/vllm-before-fix.json`). Stub backends were local and plain HTTP, which hid the cost.

**Cost per 1,000 requests**, from the pod's hourly price: $0.24 at 1 user, $0.006 at 64,
$0.004 at 128. Gemini 3.1 Flash-Lite at list price is about $0.27 per 1,000 requests of this
size. Self-hosting a small model only pays off when the GPU is kept busy; one user leaves it
about as expensive as the API (and the 1.5B model is a weaker answerer).

**Semantic cache on the real model** (160 skewed requests, 4 users):

| Cache | Hits | vLLM calls | Latency p50 | req/s |
|---|---|---|---|---|
| off | 0 | 160 | 2.01 s | 2.05 |
| on (bge-small, 0.92) | 110 (69%) | 50 | 1.4 ms | 6.76 |

**Failover:** 8 users streaming through the `local` route (vLLM, then Gemini Flash-Lite).
After 20 s the path to vLLM is killed (the relay process in front of it stops, so the Gateway
sees refused connections, like a crashed server).

| | Requests | Errors | Backend | Latency p50 |
|---|---|---|---|---|
| Before the kill | 109 | 0% | vLLM | 2.06 s |
| After the kill | 196 | **0%** | Gemini Flash-Lite | 1.61 s |

The first request answered by the fallback finished 3.4 s after the kill. No client saw an
error, because a request moves to the next backend as long as no text has been sent yet.

### Reproduce

```bash
uv run python -m pagerless_gateway.loadtest all        # about 25 min; writes results/*.json
uv run python -m pagerless_gateway.loadtest smoke      # needs GEMINI_API_KEY
uv run python -m pagerless_gateway.loadtest vllm --vllm-url https://<pod>-8000.proxy.runpod.net/v1
                                                       # about 6 min; failover needs GEMINI_API_KEY
```

Hardware: 4 vCPU cloud container, 15 GB RAM, no GPU, one run per cell (no repeats, so
differences of a few percent are noise). vLLM rows: one NVIDIA A40 48 GB on RunPod (secure cloud, Sweden), vLLM 0.28.0. Not yet run
on the M1 Mac.
