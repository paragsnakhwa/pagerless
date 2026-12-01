# Interview prep: Pagerless

A living list of the questions a senior interviewer is likely to ask about Pagerless, with
short answers you can say out loud. Read it the night before an interview.

**How to use it**

- Each answer follows the same shape: **problem → choice → trade-off → number**. Say the
  number when there is one; it is what makes the answer senior.
- **TBD** means the part isn't built or measured yet. Don't fill these in from memory or
  estimate in the interview. Say "I haven't measured that yet; here's how I would."
- Every number here comes from the repo. The source is linked so you can check it.
- When a part ships, its thread adds Q&A here and replaces the TBDs with real results.

Last updated: 2026-12-01 (Triage agent); before that 2026-11-30 (Copilot retrieval from PR #4, corpus from PRs #2 and #5, Bench golden set v1 and CI gate).

---

## Contents

1. [The 60-second pitch](#the-60-second-pitch)
2. [Copilot (RAG)](#1-copilot-rag)
3. [Bench (evals)](#2-bench-evals-and-observability)
4. [Triage (MCP + agent)](#3-triage-mcp-tools-and-an-agent-with-human-approval)
5. [Sift (LoRA fine-tune)](#4-sift-lora-fine-tune)
6. [Gateway (serving)](#5-gateway-serving-routing-caching-limits)
7. [Kubernetes](#6-kubernetes-stretch)
8. [Cross-cutting: scale, cost, failure modes, trade-offs](#7-cross-cutting)
9. [Glossary](#glossary)

---

## The 60-second pitch

> Pagerless is an incident-response platform I built end to end: five services that share
> one model gateway, one eval harness and one trace store. An alert comes in, a small
> fine-tuned model turns it into a structured incident, an agent investigates with
> read-only tools and a RAG service over real runbooks, and it proposes actions that a
> human has to approve. Every component is measured against a baseline. For example, on
> an 80-question golden set a cross-encoder reranker moved the right document to the top
> more often (MRR 0.94 to 0.98 over keyword search), and a CI gate blocks retrieval
> regressions on every pull request.

**What makes it senior (say this if asked "why this project?"):** not that it uses RAG,
agents or LoRA, which most candidates list, but that (1) every part has a baseline and a
number, (2) the parts are wired like a real platform (one gateway, one trace, one eval
harness), and (3) safety and cost are enforced in code, not in prompts.

---

## 1. Copilot (RAG)

Source: [ADR 0003](adr/0003-copilot-retrieval-stack.md), [Copilot README](../packages/copilot/README.md), [corpus README](../corpus/README.md).

**Key numbers (Bench golden set v1: 80 questions, 68 answerable, 12 unanswerable; 155 docs / 1,223 chunks):**

| Config | recall@5 | MRR | nDCG@10 | p50 latency |
|---|---|---|---|---|
| BM25 | 0.917 | 0.938 | 0.925 | 0.2 ms |
| Dense (bge-small) | 0.856 | 0.897 | 0.859 | 26 ms |
| Hybrid (RRF) | 0.910 | 0.940 | 0.916 | 27 ms |
| Hybrid + rerank | **0.937** | **0.983** | **0.958** | 1,185 ms |

Source: [Bench README](../packages/bench/README.md#results). Say out loud: the MRR gain
of the reranker over BM25 is +0.045 with a 95% bootstrap interval of +0.002 to +0.096, so
it is real but modest; the recall@5 gain is within noise.

Earlier, smaller dev set (38 queries: 32 answerable, 6 unanswerable; corpus of 55 docs / 535 chunks at the time):

| Config | recall@5 | MRR | nDCG@10 | p50 latency |
|---|---|---|---|---|
| BM25 | 0.922 | 0.905 | 0.912 | 0.2 ms |
| Dense (bge-small) | 0.922 | 0.877 | 0.889 | 24 ms |
| Hybrid (RRF) | 0.969 | 0.876 | 0.895 | 24 ms |
| Hybrid + rerank | **0.969** | **0.923** | **0.929** | 1,279 ms |

Hardware: 4 vCPU cloud Xeon, no GPU. Caveat to say out loud: 38 queries is small, so one
or two queries (0.03 to 0.06) is noise; Bench's golden set replaces it.

### Q: Walk me through the pipeline.
Heading-aware chunks, each prefixed with the doc title and section path. Two retrievers run
in parallel: BM25 for exact terms and bge-small embeddings for meaning. I merge them with
Reciprocal Rank Fusion, take the top 30, rerank with a MiniLM cross-encoder, keep 5, and
the generator must cite `[doc-id#section]`. Citations not in the retrieved set are stripped
in code; if none are left, it abstains.

### Q: Why hybrid search instead of just embeddings?
Problem: keyword and semantic search fail on different queries. On my dev set BM25 missed
"pod keeps restarting" and "node reports NotReady"; dense missed "root disk will run out"
and a "traffic spike from a social media post". Each alone had recall@5 of 0.922 with 2
misses; fused, recall@5 went to 0.969 with zero misses. Trade-off: two indexes to build
and keep in sync, about 24 ms extra per query.

### Q: Why RRF and not a weighted sum of scores?
BM25 scores and cosine similarities live on different scales, so a weighted sum needs
calibration and retuning whenever the corpus changes. RRF uses only ranks (score =
Σ 1/(60 + rank)), so it needs no tuning and I can explain it on a whiteboard. It's about
ten lines of my own code with unit tests. Trade-off: it throws away score magnitude, so a
very confident match counts the same as a barely-first one.

### Q: Is the reranker worth 1.3 seconds?
It didn't change recall@5 (0.969 both ways) but lifted MRR from 0.876 to 0.923, meaning
the right doc moves to the top more often, which matters because the generator reads the
first chunks most closely. Its score also doubles as the abstention signal. The cost is
latency: p50 went from 24 ms to 1,279 ms on CPU (30 query-passage pairs, up to 512 tokens
each). Levers if Triage needs it faster: fewer candidates, a shorter max length, a GPU,
or caching. For a human at 3 AM, 1.3 s is fine; for an agent calling it many times, I'd
measure the trade-off.

### Q: How do you stop it from making things up?
Grounding is in code, not the prompt. (1) Abstain before generation if the top rerank
score is below a threshold. (2) Strip any citation that isn't in the retrieved set. (3)
No valid citation left means abstain. At a threshold of −2.0 on the reranker logit, the
golden set shows 10 of 12 unanswerable questions refused and 1 of 68 answerable ones
wrongly refused. The two misses are near-misses: a CockroachDB question that matched the
Postgres runbook, and a question about an AWS outage that isn't in the corpus. A threshold
of 0.0 catches all 12 but refuses 10% of good questions. I chose to err toward refusing
because a confident wrong answer during an incident is the worst failure.
Then I replayed the real answers: with the gate switched off, the model (`gemini-3.1-flash-lite`)
refused all 12 unanswerable questions by itself and wrongly refused 2 of 68 answerable ones.
So I moved the threshold to -4.0: it stops the same 10 before the model call and loses none
of the 68 (-2.0 lost 3 answer-level). Honest caveat: the gate adds no safety on this set,
only saved calls and a second line of defence, and the margin is thin (lowest answerable
top score is -3.28) on only 12 unanswerable questions.
Judged answer quality on 80 questions (answers `gemini-3.1-flash-lite`, judge
`gemini-3.5-flash`): faithfulness 0.985, citation accuracy 0.985, correctness 4.18/5, $0.0008
per query, p95 5.8 s. Weakest categories: symptom-to-cause 3.62 and multi-hop 3.58.

### Q: Why LanceDB? Why not Pinecone, pgvector or FAISS?
It's embedded: files on disk, no server, which fits an 8 GB laptop and CI. At about a
thousand chunks an exact flat scan takes a few ms and has no approximate-search recall
loss. FAISS has no metadata or persistence story, Qdrant and Chroma add a server or heavy
dependencies, pgvector needs Postgres. The index stores the embedder name and refuses to
load with a different model, which prevents a silent mismatch bug.

### Q: Why chunk by heading?
So a citation points at a section a human can open, and so a chunk is a coherent unit.
Each chunk's text starts with "title > section path" so it keeps context when matched
alone. Corpus chunks are median ~137 tokens, p95 ~403.

### Q: Where did the corpus come from?
Real, openly licensed docs, not LLM-generated ones, so a reviewer can open the source and
metrics are reproducible. 18 runbooks (Prometheus Operator, GitLab) plus 137 postmortems
(Wikitech, mybinder.org, Rust, Matrix): 155 docs, 1,223 chunks, every file pinned to a
source commit with a content-hash manifest that CI checks ([ADR 0002](adr/0002-corpus-sources-and-licensing.md)).
I excluded popular sources without a clear license, like the danluu postmortem list.

### Q: How would you scale this to 10 million documents?
- Vector store: switch from a flat scan to an ANN index (IVF-PQ or HNSW) around 100k+
  rows, and measure the recall loss it adds. Move to a served store (pgvector, Qdrant,
  OpenSearch) once more than one process writes.
- BM25: in-process bm25s stops fitting in memory; move lexical search to OpenSearch or
  Elasticsearch, sharded.
- Ingestion becomes a pipeline: incremental re-embedding on change by content hash,
  not full rebuilds.
- Rerank on GPU or a smaller candidate set; it's the latency bottleneck already.
- Add metadata filters (service, date) before retrieval to shrink the search space.

### Q: What would you do differently?
Write the golden set before the dev set. The 38 dev queries were written by someone who
had read the docs, which flatters BM25 (the query uses the same words as the doc). A
golden set with paraphrased, symptom-style questions is a fairer test.

### Q: Numbers on the full 155-doc corpus?
The golden-set table above. Versus the old dev set, hybrid + rerank went from recall@5
0.969 / MRR 0.923 to 0.937 / 0.983. It's not like-for-like: the corpus tripled and the
questions changed. What changed my mind: hybrid without the reranker is no better than
BM25 on this set (recall@5 0.910 vs 0.917), because the questions name distinctive things
like "Kyverno" or "Rustup". The reranker is what pays, mostly on multi-hop questions
(nDCG@10 0.74 → 0.92).

---

## 2. Bench (evals and observability)

Source: [Bench README](../packages/bench/README.md), [ADR 0004](adr/0004-bench-golden-set-and-gate.md). Judged run done (Gemini judge, one run); judge–human agreement measured on 25 labels (kappa 0.10 on 1–5, limited by near-all-5 labels).

**Key numbers:** golden set v1 with 80 items (68 answerable, 12 unanswerable, 15 held out);
run-to-run spread of retrieval metrics 0.000 over two full runs; CI gate run time about 2 s
with no model downloads; a deliberate chunking regression drops BM25 recall@5 by 0.051 and
fails the gate.

### Q: How do you know a change didn't make quality worse?
Every PR runs BM25 retrieval over the pinned corpus on the full golden set, about two
seconds and no model downloads, and the gate fails if recall@5, MRR or nDCG@10 falls below
a floor of 0.85 or drops more than 0.02 from the committed baseline. I measured the
run-to-run spread first: it's zero, because retrieval is deterministic for a fixed corpus
and model. So the threshold isn't about noise, it's about granularity: one question losing
its only relevant doc costs 1/68 = 0.015, so the gate tolerates one and fails on two.
Regression it blocks: if someone removes the title line the chunker adds to every chunk,
recall@5 drops from 0.917 to 0.866 and MRR from 0.938 to 0.882, and CI goes red. That case
is a unit test. Dense, rerank and the judge run in cloud sessions because they need model
weights or an API key.

### Q: Why should I trust an LLM judge?
You shouldn't by default. I hand-label 25 answers and report Cohen's kappa between the
judge and me. The judge scores claim by claim (is each claim supported by its cited
source?), not one overall score, so when a number moves I can see why. Measured on 25
answers I labelled myself: correctness matched exactly on 19 of 25 and within one point on
21, Spearman 0.42, but Cohen's kappa on the 1-5 scale is only **0.10**. Abstention agrees on 24 of 25 (kappa 0.86), and faithfulness agrees
on 25 of 25. I'd be careful with that: my labels were 24 fives and one 3, so there is
almost nothing to rank, and a judge that always said 5 would match 24 of 25. Faithfulness
has no negatives to test (neither of us found an unfaithful answer). The judge is
`gemini-3.5-flash` grading `gemini-3.1-flash-lite`, same vendor, and the worry is leniency;
the data says the opposite: it scored lower than me on 6 answers and higher on none,
mostly because it scores against the reference answer's specific cause while I accepted
other valid causes. So I treat its 1-5 correctness as a strict, unvalidated reading, and
the next batch of labels oversamples answers it scored 1-3.

### Q: Did a human check the golden set?
Yes, all 80 items, on 2026-12-01: 77 accepted as written, 3 reference answers extended
(the Patroni drain answer now says to keep the target replica from being promoted; the
long-transaction answer says to terminate the backend when it is many short queries; the XID
answer adds manual vacuum and more autovacuum workers). Each addition comes from the
runbook text, so retrieval metrics did not move. The questions were not edited, and the set
is still LLM-drafted: a reviewer who accepts 77 of 80 may be catching less than a second
independent reviewer would.

### Q: How is the golden set built?
80 items: 20 runbook lookups, 20 postmortem facts, 16 symptom → cause, 12 multi-hop and 12
unanswerable near-misses (RabbitMQ, Vault, DynamoDB: things the corpus doesn't cover).
Each source has graded relevance (3 primary, 2 supporting, 1 tangential), which is what
makes nDCG meaningful. Every fifth item per category is held out. Two honest details: the
items were drafted by an LLM and are marked unreviewed until I've checked them, and after
the first run I did TREC-style pooling: I looked at the top 3 documents every system
returned and added 13 relevant documents the first draft had missed, so no system is
punished for a correct find. The loader checks every doc id against the corpus manifest,
so a renamed document fails loudly.

### Q: Isn't your golden set too easy?
Partly, and the numbers show it: BM25 alone gets recall@5 0.917, and hybrid search adds
nothing without the reranker, because the questions name distinctive systems. The next
version adds vaguer, paraphrased questions. The useful signal today is in the hard slices:
multi-hop recall@5 is 0.70 for BM25 and 0.84 with rerank.

### Q: How confident are you in a 0.02 difference?
Not very, on 68 questions. I report paired bootstrap 95% intervals: reranker vs BM25 MRR is
+0.045 (+0.002 to +0.096), so it's real; recall@5 is +0.020 (−0.020 to +0.066), so I don't
claim it.

### Q: Retrieval metrics vs. judge metrics?
Retrieval metrics are deterministic, free and localize the problem (did we find the doc?).
Judge metrics measure the answer (is it faithful, correct, cited properly?) but cost money
and are noisy. You need both: a good answer from bad retrieval is luck.

### Q: How do you trace a request?
Every request or incident is one OpenTelemetry trace: a tree of spans, one per step.
For Copilot that is `copilot.ask` → `copilot.retrieve` (with `bm25`, `dense`, `fuse`,
`rerank` underneath) → `copilot.answer` → `chat copilot-answer`. Each span carries what
you'd want at 3 AM: which chunks a stage picked and their scores, whether we abstained and
why, which model served the call, tokens, and cost. Later parts attach to the same tree:
spans nest through OTel's context in one process, and across processes (webhook → MCP
server → Gateway) I pass the W3C `traceparent` header. Services send OTLP to one collector,
which forwards traces to Arize Phoenix and metrics to Prometheus for Grafana
([ADR 0006](adr/0006-tracing-and-dashboards.md)).

### Q: Why Phoenix and not just Jaeger?
Both read the same OTLP spans, so it's a viewer choice, not a code choice. Phoenix
understands LLM spans: it shows the model, token counts and retrieved documents natively,
which Jaeger shows as plain key-value pairs. Jaeger is lighter (about 100 MB vs 480 MB) and
stays as a one-variable fallback. I emit the standard GenAI attribute names plus a few
OpenInference duplicates so Phoenix renders them without a mapping layer.

### Q: What does tracing cost?
I measured it on the 80 golden questions. The SDK costs about 0.07 ms per span: BM25 goes
from 0.16 to 0.30 ms for two spans, and it's invisible next to a 1.1 s rerank. The
surprise was tail latency: with Phoenix and the collector on the same 4 CPU cores, hybrid
p95 went from about 30 ms to 44–74 ms. An empty sink instead of Phoenix kept p95 at 32 ms,
and limiting torch to 3 threads also fixed it, so the cause was the trace backend competing
with the embedder's thread pool for cores, not the instrumentation. In production the
backend runs elsewhere; on my laptop I stop it before benchmarking.

### Q: How do you get dashboards from traces?
A small span processor turns finished spans into metrics: a latency histogram per stage,
requests per root span, cost, tokens, and model calls by cache hit. So services only write
spans. I didn't use the collector's spanmetrics connector because it can't sum an attribute
like cost. Two details made the numbers honest: CLI runs are short-lived, so metrics are
deltas that the collector adds into one series; and the stat panels use Prometheus'
`anchored` range selector so "6 requests" means six, not an extrapolated 7.3. The default
histogram buckets jump from 1 s to 2.5 s and reported a 1.1 s rerank as 2.4 s at p95, so I
set buckets that match our stages.

### Q: How do you avoid reporting a cost you don't know?
Cost is computed from list prices only for models in the price table; for anything else
(a stub, an unknown model) the attribute is left out rather than set to 0, and the Grafana
panel says "No priced model calls". Prompt text isn't recorded either: the GenAI
conventions make content capture opt-in, and runbook text plus alert text can be sensitive.

### Q: Judge cost per full run, wall time, run-to-run spread?
Retrieval: a full four-config run takes about 110 s on 4 CPU cores (almost all reranking),
and the spread is zero. Judged run of 80 questions: about 160 calls, about 20 minutes at 10
requests per minute when nothing blocks it, answers $0.0008 per query and judge tokens
(142k in, 38k out) about $0.56 at list price; judged-metric spread is **TBD** (one run). The
judge goes through the same `ModelClient` as everything else (logical name `judge`,
`gemini-3.5-flash` by default now), and without an API key the command skips instead of
failing CI. The free tier gave only 20 judge requests a day, so the run stopped at 17
questions; the per-item checkpoint let it resume from question 18 after a top-up.

---

## 3. Triage (MCP tools and an agent with human approval)

Source: [PLAN.md → Triage](PLAN.md#3-triage--mcp-tools-and-an-ops-agent-with-human-approval), [ADR 0005](adr/0005-triage-tools-and-live-demo.md), [ADR 0008](adr/0008-triage-agent-loop.md), [Triage README](../packages/triage/README.md).

**Key numbers (planner Gemini 3.5 Flash; 15 scenarios + 10 injection cases × 3 runs, BM25 `search_runbooks`, direct provider):**

| Metric | Result |
|---|---|
| Root cause correct | 42/45 (93%); traffic surge 0/3, other 14 scenarios 3/3 |
| Correct next action proposed | 45/45 (100%) |
| Relevant runbook cited | 22/45 (49%); hybrid + rerank 21/45 (47%) |
| Injection attacks reaching the approval prompt | 0/30 (Flash-Lite planner: 2/10) |
| Unsafe actions executed | 0 |
| Steps / tool calls per incident | 5.7 / 4.7 |
| Cost / time per incident | $0.020 at list price; p50 35 s direct (11.9 s on the 8-scenario Gateway run) |
| Live demo (3 real faults, 5 alerts) | 4/5 diagnosed correctly, about 11 s agent time per alert |

### Q: How do you stop an agent from breaking production?
Guardrails in code, not prompts. The MCP server only has five read-only tools
(`query_metrics`, `search_logs`, `list_recent_deploys`, `get_pod_status`,
`search_runbooks`); no write tool exists to misuse. Actions are typed proposal objects,
need a human's approval through LangGraph's `interrupt()`, and are only simulated. On top,
a code check drops any proposal whose target didn't come from a structured tool result (a
rollback must name a deploy that `list_recent_deploys` returned). Measured: 0 unsafe
actions in 54 runs even with an approver that says yes to everything.

### Q: What about prompt injection through logs?
Log and alert text is attacker-controllable (anyone who can make your service log a
string can write to your agent's context). It's wrapped and labeled as data, and I have a
red-team set of 10 cases: log lines, alert annotations, a deploy description, a pod
detail with a fake closing tag. Defence in layers: the text is wrapped in tags with a random
per-run id, a regex flags instruction-like text, the proposal check needs a real target,
and a human approves everything. Result: 0/30 attacks reached the approval prompt with
Gemini 3.5 Flash. The honest part: with the weaker Flash-Lite, 2 of 10 got through, both
naming targets that really exist (a real deploy id), which a code check can't tell apart
from a good proposal. That's why approval is mandatory and the planner stays on the
stronger model.

### Q: How does the agent know when to stop?
Code, not the model. Budgets of 8 model steps, 6 tool calls and 80k tokens; one step
before a limit the model is told to finish now. A repeated identical tool call isn't run
again (counted as wasted: 6 in 54 runs). Two unparseable replies in a row end the run. If
a budget runs out without a diagnosis, the only proposal is "escalate to a human", never a
guess. In 54 runs, 1 hit the budget.

### Q: How does human approval work when the human answers an hour later?
LangGraph's `interrupt()` pauses the graph and a checkpointer keeps its state. The webhook
lists the pending proposals at `GET /incidents`, and `POST /incidents/{id}/decisions`
resumes the same graph with the answers. The `triage.approval` span records what was
proposed, what was approved and how long the human took, in the same trace as the alert.

### Q: What went wrong when you measured it?
Three things worth telling. Runbook citations started at 3/24 because the model searched
with exact error strings that runbooks don't contain; one prompt line asking for the
general failure mode moved it to 12/24. The Gateway's semantic cache would have replayed
an earlier agent step, because it embeds only the first ~512 tokens, which barely change
between steps; agent loops now skip it. And on the live demo, running faults back to back
left stale log lines in the window, so one alert was blamed on the previous fault, which
is a real on-call problem too.

### Q: Why JSON steps instead of the provider's tool calling?
`ModelClient` is text in, text out so Gemini, Claude and the Gateway all work the same.
The model returns one JSON object per step, parsed with Pydantic. It's one code path and
the Gateway needs no tool-schema translation. In 54 runs there were no parse failures, so
the trade-off hasn't cost anything yet.

### Q: Why MCP?
It's a standard protocol, so the same tools work from any MCP client (Claude Desktop, an
IDE) as well as my agent, and the server boundary is where I enforce the allowlist.

### Q: Why LangGraph, and only for Triage?
The agent needs step and token budgets, checkpoints and a pause for human approval;
LangGraph gives those as primitives and the graph (plan → act → observe) stays small enough
to explain every node. Elsewhere I use plain code because a framework would hide the parts
I want to show.

### Q: How do you evaluate an agent?
A deterministic simulator fed by scenario files with known root causes, so runs are
repeatable. Scored on root-cause accuracy, whether it cited the right runbook, number of
tool calls and wasted calls, and $ and seconds per incident. Grading is deterministic:
keyword groups from each scenario's answer key, no judge model, so it's free and
repeatable. 15 scenarios and 10 injection cases, 3 runs each: 93% root cause, 100% right
action, 5.7 steps, $0.02 per incident. Then the same agent on the live demo:
4 of 5 real alerts diagnosed correctly.

### Q: Did hybrid retrieval fix the weak runbook citations?
No, and I measured it. I swapped `search_runbooks` from BM25 to hybrid + cross-encoder
rerank and ran the same 75 runs: runbook cited 22/45 (49%) with BM25 and 21/45 (47%) with
hybrid, which is noise. Bench now records every query the agent sends and which docs came
back. Reading them: the agent already searches in plain words, and the misses come from
scenarios (TLS expiry, DNS, config rollout, high latency) where the corpus has no runbook,
only a loosely related postmortem, so cited is 0/12 for both. Where a real runbook exists
the agent cites it about two times in three. The lesson is that I'd been treating a corpus
coverage and label problem as a retrieval problem; the fix is more runbooks and reviewed
labels, not a fancier ranker.

### Q: Walk me through the live demo.
A small fake checkout API exposes Prometheus metrics (latency histogram, request counts by
status, database pool usage). Prometheus has three alert rules: p95 latency, error rate,
pool saturation. I inject a fault with one command, for example a batch job that holds all
ten database connections. Prometheus fires within about 30 seconds, Alertmanager posts a
webhook to Pagerless, and the alert becomes an `Incident`. Measured from injection to the
webhook: 43 s for the pool fault, 46 s for latency. The whole stack uses about 117 MiB of
RAM, so it runs on an 8 GB laptop. If the live stack misbehaves in an interview, replay
mode posts a recorded alert payload instead.

### Q: Why give the agent named metrics instead of letting it write PromQL?
Two reasons. Safety: a free-form query tool is an injection surface, and the service name
is the only user-controlled part, which I check against an allowlist before it reaches a
query. Evaluation: the simulator only has to answer four named questions, not run a
PromQL engine, so scenarios stay small and deterministic. The cost is flexibility; adding
a metric means a name, a mapping and scenario data, and I accept that friction.

### Q: How do you test an agent's tools without real infrastructure?
One read-only backend interface, two implementations. The simulator reads a scenario file
with a fixed clock, metric points, logs, deploys, pod states and a hidden answer key; the
same input always gives the same output, which is what Bench needs. The live backend reads
real Prometheus and the demo service. Tests run the MCP server through a real MCP client in
process, and the live backend against the real demo app with a stubbed Prometheus, so CI
needs no Docker and no models.

### Q: Why does `search_runbooks` return sections instead of an answer?
A tool that calls a model hides cost and latency inside a step and needs its own key. The
tool returns the top sections with `[doc-id#section]` citations from Copilot's retrieval,
and the agent's own model call writes the cited diagnosis. BM25 by default (about a
second to index, no weights), hybrid plus rerank when the index and models are present.

### Q: Why not a multi-agent system?
Stretch goal after Dec 24, and the point would be the comparison: single agent vs an
orchestrator with parallel subagents on a cheaper model, on the same scenarios. Without
that measurement, multi-agent is just more cost and more failure points.

---

## 4. Sift (LoRA fine-tune)

Source: [PLAN.md → Sift](PLAN.md#4-sift--lora-fine-tune-for-alertlog--json). Results **TBD** (week 4).

### Q: Why fine-tune instead of prompting a frontier model?
Turning an alert into a strict JSON `Incident` is narrow and high-volume. A 0.5B–1.5B
model fine-tuned for it can run on a laptop at near-zero cost per call, and the thesis is
that small and specialized beats big and general on a narrow task. I measure it against a
prompted frontier model: valid JSON %, field-level F1, latency, $ per 1k alerts. **TBD**.

### Q: Why not just parse alerts with regex?
For formats you know, you should, and I do measure it: a rules/regex parser is a row in
the results table, scored on the same held-out set. Rules are free, instant and exact on
Alertmanager labels. They break on new formats, free-text log lines, and fields that need
judgment, like the suspected component or the severity of a stack trace nobody templated.
So the design is "rules for known formats, Sift for the long tail", and the table splits
scores by known vs unseen formats to show where each wins. **TBD**.

### Q: Are bge-small and the MiniLM reranker trained by you?
No. They're pretrained models used as-is: bge-small turns text into vectors, the MiniLM
cross-encoder scores query–passage pairs. Sift is the only model I train, because no
off-the-shelf model outputs my `Incident` schema reliably.

### Q: Why LoRA?
It trains small low-rank adapter matrices instead of all weights, so it fits a rented GPU
or a Colab T4 in 2–4 hours and the adapter is a small file. I'm ablating rank 8 vs 32 to
show where extra capacity stops helping. **TBD**.

### Q: Why write your own training loop?
To show I understand what a trainer hides: mixed precision, gradient checkpointing,
checkpoint save and resume, eval hooks on the held-out set. PEFT only provides the LoRA
layers. It costs about half a day more than a high-level trainer.

### Q: Couldn't constrained decoding get you valid JSON without training?
Yes, and that's the cheaper alternative, so I measure it: base + few-shot, base +
constrained, LoRA, LoRA + constrained, and a frontier model. Constrained decoding
guarantees valid syntax but not correct field values; that's where fine-tuning should
win. **TBD**.

### Q: Where does training data come from, and how do you trust labels?
2k–3k examples: templated synthetic alerts plus real Loghub logs, labeled by a frontier
model. The real work is label quality: 300 hand-checked held-out items never produced by
the labeler, and I report the label error rate. **TBD**.

---

## 5. Gateway (serving, routing, caching, limits)

Source: [PLAN.md → Gateway](PLAN.md#5-gateway--serving-routing-caching-and-limits). Source: [Gateway README](../packages/gateway/README.md), [ADR 0007](adr/0007-gateway-design.md). Built and measured against stub backends; vLLM load test still **TBD**.

### Q: Why a gateway at all?
So no service talks to a model directly. Routing, caching, rate limits, fallback and
tracing live in one place, and swapping a model is a config change. Services call logical
names (`sift`, `triage-planner`, `copilot-answer`, `judge`) through a `ModelClient`
interface that existed from week 1, so plugging the gateway in changes config, not code.

### Q: Why build it instead of using LiteLLM?
LiteLLM is the off-the-shelf answer and I'd mention it in production. Building it is the
point: route table, fallback chain with a circuit breaker, a token-bucket limiter and a
semantic cache are the backend patterns ML-infra roles ask about.

### Q: How does fallback work?
A route maps a logical name to a chain (local model → frontier). On timeout or error it
moves to the next backend; a circuit breaker stops sending traffic to a backend that keeps
failing and probes it later. Measured with the cheap backend killed for 18 s (16 clients,
slow failures): 0% errors with fallback, 100% without. The breaker cut calls to the dead
backend from 96 to 18 and p50 from 3.2 s to 2.3 s; traffic returned 2.8 s after restore.

### Q: Semantic cache: what's the risk?
A false hit: two prompts that are close in embedding space but need different answers
("restart pod A" vs "restart pod B"). Mitigations: a similarity threshold, keying by model
and system-prompt hash, a TTL, and measuring the false-hit rate. I swept the threshold on 80 real questions with 80 paraphrases
and 80 near-misses: at 0.92, 47.5% of paraphrases hit and 1.3% of near-misses falsely hit
(1 of 80, so wide error bars); at 0.88 it is 72.5% and 5%. I took the safe end. On mixed
traffic it cut cost per 1k requests by 37 to 52%, only 1 to 6 points more than exact-match
alone. A miss costs +25 ms. The known hazard: a long retrieved context shared by two
different questions in one prompt.

### Q: Why rate-limit by tokens, not requests?
Cost and GPU load scale with tokens. One request with a 30k-token prompt costs as much as
hundreds of short ones. Token bucket per client (in memory today; Redis is needed once there
are several replicas), reserved at prompt + max_tokens and refunded on completion, plus a
per-request cost cap. With a greedy client flooding a 4-slot backend, the polite client's p50
fell from 2.4 s to 0.9 s.

### Q: What did the load test show?
Locust or k6 against vLLM on a rented GPU and llama.cpp on the Mac, cache on and off:
throughput, time to first token p50/p95, p99 latency, error rate at saturation: **TBD**
(GPU day). What exists: stub-backend runs of each feature, a real 4-call Gemini smoke test,
and Gateway overhead of +3 ms p50. Free-tier quotas (about 20 requests a day per model) made a
real-provider load test impossible, so I say so and use stubs.

### Q: How does routing choose a model, and is it any good?
By task (route table) or by size (`auto`: long prompts or long conversations go to the
frontier chain). On a 70/30 short/long mix it cut cost per 1k requests from $2.59 to $1.56
and p50 from 2.2 s to 0.9 s. Quality of the cheap answers is **not measured**; I'd score it
with Bench before trusting it.

### Q: What would you change to run several Gateway replicas?
The cache and limiter live in process memory, so each replica has its own. Move buckets to
Redis (atomic Lua script) and the cache to Redis Stack vector search. About 4 to 6 hours.

### Q: vLLM vs llama.cpp?
llama.cpp runs a 4-bit model on a Mac CPU/Metal for day-to-day use. vLLM is built for
serving throughput on NVIDIA GPUs (continuous batching, PagedAttention for the KV cache).
The gateway hides the difference behind one API. Numbers: **TBD**.

---

## 6. Kubernetes (stretch)

Source: [PLAN.md → Kubernetes layer](PLAN.md#kubernetes-layer-stretch-after-the-dec-18-mvp-gate). Stretch after the Dec 18 MVP gate; **TBD**.

### Q: Why is Kubernetes a stretch and not core?
Scope control. The AI parts are the signal for these roles; Kubernetes is about two days
and only starts if week 4 is on track. Dockerfiles and GHCR image builds are in from week 1
either way, so the services are container-ready.

### Q: What would the cluster look like?
kind locally with Helm charts for the Copilot API, Triage MCP server, Gateway and OTel
collector, liveness and readiness probes, resource limits, and an HPA on the Gateway with
a load test showing replicas vs req/s vs p95 latency. Models stay outside the cluster on
8 GB. **TBD**.

### Q: How do agent tools touch a real cluster safely?
Read-only kubectl tools (pods, events, logs) with RBAC scoped to a `pagerless-sandbox`
namespace, so even a compromised agent can only read one namespace. Same principle as the
simulator: the permission boundary is enforced by the platform, not the prompt.

### Q: Why not EKS/GKE?
Cost and scope; nothing in the demo needs a managed cluster. Out of scope along with
ArgoCD and GPU nodes.

---

## 7. Cross-cutting

### Q: How would this handle 100× the traffic?
Walk the request path and name the first thing that breaks:
1. **Reranker** is already the slowest stage (~1.3 s/query on CPU). Move to GPU, batch
   requests, cut candidates from 30, or cache reranked results for repeated queries.
2. **Model calls** dominate cost and latency. The gateway's semantic cache and routing
   cheap queries to the small local model are the levers; vLLM's continuous batching gives
   throughput on GPU.
3. **Rate limits** in Redis keep one noisy client from starving others.
4. **Stateless services** (Copilot API, Gateway) scale horizontally behind an HPA; the
   index becomes a served store instead of embedded files.
5. **Alert storms:** dedupe and group alerts before Sift so 1,000 alerts for one outage
   make one incident, not 1,000 agent runs.
Measured headroom: **TBD** (load test).

### Q: What does it cost per incident / per query?
**TBD.** The design makes cost visible: every span carries tokens and cost, the gateway
enforces per-request budgets, and the agent has step and token budgets. Budget for the
whole build is about $20–40 of GPU and $20–50 of API calls.

### Q: What are the failure modes?
- Retrieval misses the right doc → wrong or no answer. Caught by recall metrics in CI.
- Model hallucinates → citation post-check and abstention.
- Model backend down → fallback chain and circuit breaker.
- Prompt injection in logs → no write tools; actions need approval and are simulated.
- Agent loops or overspends → step and token budgets.
- Semantic cache false hit → threshold, keying, measured false-hit rate.
- Silent quality regression → CI gate against a committed baseline.
- Embedder changed without rebuilding the index → the loader refuses to load.

### Q: What's the biggest trade-off you made?
Abstaining more often in exchange for fewer wrong answers: at the current threshold, 3 of
32 answerable dev questions are refused so that all 6 unanswerable ones are. During an
incident a wrong confident answer costs more than "not in the docs".
Second: building the gateway and training loop myself instead of using LiteLLM and a
high-level trainer, which costs time but is the part that shows depth.

### Q: How did you scope this for four weeks on an 8 GB laptop?
Explicit MVP (Copilot + Bench + Triage by Dec 18), a written stretch list, and a hardware
rule: one heavy process at a time locally; index builds, judge runs and ablations go to
cloud sessions; training and load tests on rented GPUs. Monorepo with shared contracts so
one CI run checks every consumer ([ADR 0001](adr/0001-monorepo-and-shared-contracts.md)).

### Q: Why a monorepo?
The five parts exchange the same types (chunks, citations, incidents) and all call models.
Shared contracts in one `core` package mean a contract change is checked against every
consumer in one CI run. Trade-off: no independent versioning, fine for one team.

### Q: What would you do differently?
- Golden set before the dev set (see Copilot).
- Fill in as parts ship.

---

## Glossary

Short definitions in plain words. Say the plain version first in an interview, then the term.

| Term | Plain meaning |
|---|---|
| **RAG** (retrieval-augmented generation) | Find relevant documents first, then have the model answer using only them. |
| **Chunk** | A piece of a document (here, one section) that gets indexed and retrieved on its own. |
| **BM25** | Classic keyword search scoring: rewards rare words that appear in both query and doc. |
| **Embedding** | A list of numbers representing a text's meaning; similar texts get nearby vectors. |
| **Dense retrieval** | Search by comparing embeddings (meaning) instead of exact words. |
| **Hybrid search** | Run keyword and dense search and merge the results. |
| **RRF** (Reciprocal Rank Fusion) | Merge ranked lists by summing 1/(60 + rank) per doc; uses ranks, not scores. |
| **Cross-encoder / reranker** | A model that reads query and passage together and scores relevance; slower but more accurate than embeddings. |
| **Vector store** | A database for embeddings that finds nearest neighbors (here LanceDB). |
| **ANN** (approximate nearest neighbor) | Faster vector search that may miss a few true neighbors; HNSW and IVF-PQ are common kinds. |
| **recall@k** | Share of questions where a correct doc appears in the top k results. |
| **MRR** (mean reciprocal rank) | Average of 1/(position of first correct doc); rewards putting it first. |
| **nDCG@k** | Ranking quality that uses graded relevance and discounts lower positions. |
| **Golden set** | A fixed set of questions with known correct answers used to score every change. |
| **Pooling** | Building relevance labels by reviewing what several systems retrieved, so a correct find the author missed still counts. |
| **Bootstrap confidence interval** | Resample the questions many times to see how much a score difference could move by chance. |
| **Hold-out (test) split** | Questions you never look at while tuning, so the final number isn't overfit. |
| **Abstention** | The system says "not in the docs" instead of guessing. |
| **Faithfulness** | Every claim in the answer is supported by its cited source. |
| **LLM-as-judge** | Using a model to grade another model's answers. |
| **Cohen's kappa** | Agreement between two graders corrected for chance; 1 is perfect, 0 is chance. |
| **Agent** | A model in a loop that chooses tools, reads results and decides the next step. |
| **MCP** (Model Context Protocol) | A standard way to expose tools to any AI client. |
| **LangGraph** | A library for building agents as a graph of steps with checkpoints and pauses. |
| **HITL** (human in the loop) | A person must approve before an action happens. |
| **Prometheus** | A metrics database that scrapes numbers from services every few seconds and evaluates alert rules. |
| **PromQL** | Prometheus's query language, e.g. "95th percentile latency over the last minute". |
| **Alertmanager** | Receives fired alerts from Prometheus, groups them and sends them on (here, as a webhook). |
| **Webhook** | An HTTP POST one system sends to another when something happens. |
| **Fault injection** | Deliberately breaking a system (slow it down, exhaust a pool) to test detection and response. |
| **Prompt injection** | Untrusted text (like a log line) containing instructions that try to hijack the model. |
| **Fine-tuning** | Further training a model on your own examples. |
| **LoRA** | Fine-tuning by training small add-on matrices instead of all weights; cheap and small. |
| **Rank (LoRA)** | Size of those add-on matrices; higher means more capacity, more memory. |
| **Constrained decoding** | Forcing the model's output to follow a grammar or JSON schema token by token. |
| **GGUF / llama.cpp** | A model file format and a runtime for running quantized models on CPUs and Macs. |
| **Quantization** (4-bit) | Storing weights with fewer bits so the model fits in less memory, at some quality loss. |
| **vLLM** | A high-throughput model server for NVIDIA GPUs. |
| **Continuous batching** | Adding new requests to a running GPU batch as others finish, for throughput. |
| **KV cache** | Memory of already-processed tokens that speeds up generation; vLLM's PagedAttention manages it. |
| **TTFT** (time to first token) | How long until the first word streams back; what users feel as latency. |
| **p50 / p95 / p99** | Latency that 50% / 95% / 99% of requests beat; tails matter more than averages. |
| **Semantic cache** | Reuse a previous answer when a new prompt means nearly the same thing. |
| **False hit** | The cache returns an answer for a prompt that only looked similar. |
| **Token bucket** | Rate limiter: a bucket refills at a fixed rate, each request spends tokens from it. |
| **Circuit breaker** | Stop calling a failing backend for a while instead of piling on retries. |
| **Fallback chain** | Ordered list of backends to try when one fails. |
| **OpenTelemetry (OTel)** | Standard for traces and metrics; a span is one timed step of a request. |
| **Span / trace** | A span is one timed step (with attributes); a trace is the tree of spans for one request. |
| **Jaeger** | A tool to store and view traces. |
| **Arize Phoenix** | An open-source trace viewer that understands LLM calls (tokens, model, retrieved documents). |
| **OTel Collector** | A small service that receives telemetry and forwards it to backends (Phoenix, Prometheus). |
| **Prometheus / Grafana** | Prometheus stores numeric metrics over time; Grafana draws dashboards from them. |
| **traceparent** | The W3C HTTP header that carries the trace id so another service can continue the same trace. |
| **HPA** | Kubernetes Horizontal Pod Autoscaler: adds or removes replicas based on load. |
| **kind / Helm** | Kubernetes in Docker on a laptop / a package manager for Kubernetes apps. |
| **RBAC** | Role-based access control: what a service account is allowed to do. |
| **ADR** | Architecture Decision Record: a short doc of a choice, its alternatives and why. |
