# Pagerless Bench: design v0.1

Status: designed 2026-11-28, built into the monorepo 2026-11-30. The resolutions below
override the original text where they differ; **[GUESS]** and **[ASK]** markers are kept so
the reasoning stays visible. Results live in [README.md](README.md).

**Resolved (2026-11-30):**
- Golden set: 80 items in the target mix below (`data/golden/v1.jsonl`), against the pinned
  155-doc corpus. All LLM-drafted and not yet human-reviewed; pooled relevance review done.
- Hold-out: yes, 20% per category (`split: test`, 15 items).
- Corpus: real, openly licensed runbooks and postmortems (ADR 0002).
- Monorepo: yes (`packages/bench`), runner imports Copilot directly.
- Judge: frontier model through `pagerless_core.AnthropicModelClient`, logical name `judge`,
  default `claude-opus-5-5`; a local judge for per-PR CI is still open. Not run yet: no API key.
- Gate: retrieval on every PR with BM25 only (no model downloads in CI); thresholds set from
  a measured spread of zero (see `configs/copilot-retrieval.yaml`).
- OpenTelemetry tracing moves to week 4 of the plan.

## 1. Goal and non-goals

Bench answers one question on every change to Pagerless Copilot: *did retrieval or
answer quality get worse, and what did it cost?* It ends each run with a results table.

In scope for weeks 1 to 2: golden set, retrieval metrics, LLM-as-judge, CI gate.
Out of scope until later: OpenTelemetry tracing and cost/latency dashboards (section 7
describes the seam only), online evals, human preference labeling UI.

## 2. Golden set

### Format

JSONL, one `GoldenItem` per line (`src/pagerless_bench/schema.py`). Example:

```json
{"id": "sym-pg-conn-001",
 "question": "Alert: 'remaining connection slots are reserved...'. What should I check first?",
 "reference_answer": "Postgres hit max_connections. Check pool sizing...",
 "sources": [{"doc_id": "runbook-postgres-connection-exhaustion", "relevance": 3},
             {"doc_id": "runbook-pgbouncer", "relevance": 2}],
 "category": "symptom_to_cause", "difficulty": "medium", "tags": ["postgres"],
 "provenance": {"method": "hand_written", "created": "2026-11-28"}}
```

Key choices:

* **Graded relevance (1 to 3)** per source, so nDCG can reward ranking the primary
  runbook above a tangential one. 3 = primary, 2 = strongly supporting, 1 = tangential.
* **Doc-level ids, optional `evidence` quote.** Chunk ids change every time chunking
  changes; doc ids don't. The evidence quote lets us re-anchor to chunks later if we want
  chunk-level metrics, and gives the judge something concrete.
* **Validation that fails loud:** unanswerable items must have no sources, multi-hop must
  cite 2+ docs, ids unique, and (with `--corpus-manifest`) every doc_id must exist in the
  corpus. All problems are reported in one pass.
* **Provenance** records whether an item was hand-written, LLM-drafted then reviewed, or
  mined from a doc. Lets us report metrics separately and catch "LLM wrote the question
  and the answer, so of course the LLM gets it right" bias.

### Target mix for 80 items **[GUESS: 80 is the middle of the 50 to 100 range]**

| category | count | why |
|---|---:|---|
| runbook_lookup | 20 | bread and butter; tests lexical + semantic match |
| postmortem_fact | 20 | tests recall over long narrative docs |
| symptom_to_cause | 16 | the real on-call use: alert text in, cause + runbook out |
| multi_hop | 12 | needs 2+ docs; where hybrid search and rerank should help most |
| unanswerable | 12 | measures abstention; a confident wrong answer at 3am is the worst outcome |

Difficulty roughly 30% easy, 45% medium, 25% hard.

### How to build it (about 6 to 8 hours total)

1. **Freeze a corpus snapshot first.** Pin the runbooks and postmortems by commit hash or
   content hash, and emit `corpus_manifest.txt` (one doc_id per line). Golden items are
   only valid against a pinned corpus.
2. **Hand-write 30** (2 to 3 h). Write questions *before* reading the target doc closely,
   the way an on-call engineer would phrase them (vague, alert text pasted in, wrong
   terminology). Then find the sources and write the reference answer.
3. **LLM-draft 60, keep about 40** (2 h). Prompt a model with a doc and ask for
   on-call-style questions plus answers. Review every one; reject or rewrite anything
   that copies the doc's phrasing (it inflates lexical retrieval). Expect to discard a third.
4. **Mine 10 from postmortems** (1 h). Each postmortem's summary gives a free root-cause
   question and reference answer.
5. **Write the unanswerables** last: plausible questions about things the corpus does not
   contain (internal phone numbers, a service that isn't documented, a future date).
6. **Hold out 20%** as a test split that you never look at while tuning Copilot. Report
   both dev and test numbers. **[ASK]** worth doing at this size, or is that over-engineering?
7. Run `bench validate --corpus-manifest corpus/manifest.txt` in CI.

Versioning: the golden set file is versioned (`v1.jsonl`, `v2.jsonl`). A baseline is
only comparable against the same golden-set version, and the run report records it.

## 3. Retrieval metrics

Implemented in `metrics.py`, document-level, macro-averaged over answerable items, at
k in {1, 3, 5, 10}.

| metric | what it tells you | headline? |
|---|---|---|
| recall@k | did the right docs make it into the context window at all | **recall@5** (Copilot will likely pass ~5 chunks to the LLM) **[GUESS]** |
| MRR | how high the first right doc ranks | yes |
| nDCG@k | ranking quality with graded relevance; rewards primary source first | **nDCG@10** |
| hit_rate@k | any relevant doc in top k (easy to explain) | no, for the README |
| precision@k | noise in the context | no, diagnostic |

Edge-case decisions (all tested): duplicates in a ranking collapse to first occurrence;
precision divides by k, not by number retrieved; recall and nDCG raise on items with no
relevant docs, so unanswerables are skipped by the retrieval runner and scored by the
judge instead.

Later, if useful: per-category breakdown (cheap, in per_item already), chunk-level recall
using the evidence quotes, and bootstrap confidence intervals so a 0.01 change on 80
items isn't over-read.

## 4. LLM-as-judge rubric

Implemented in `judge.py` (prompt, parsing, scoring). Provider-agnostic `JudgeClient`
protocol, so the judge can be a local model or an API model.

| dimension | how scored | aggregate |
|---|---|---|
| **faithfulness** | judge splits the answer into atomic claims, marks each supported or not *by the retrieved context only* | supported / total claims |
| **citation accuracy** | for each claim with a `[doc-id]` citation, does that doc's context support it | supporting / cited claims |
| citation coverage | share of claims that carry any citation | cited / total |
| correctness | 1 to 5 vs reference answer, anchored descriptions in the prompt | mean, and % scoring >= 4 |
| abstention | unanswerable items: did it decline instead of inventing | % abstained |

Why claim-level instead of one holistic 1 to 10 score: it's more reproducible, it
explains *why* a score dropped, and it's the same approach as RAGAS-style faithfulness,
which interviewers will recognize.

Reliability plan:

* Temperature 0, rubric version stamped in every result (`RUBRIC_VERSION`).
* **Calibrate the judge against yourself**: hand-label 25 answers, report judge vs human
  agreement (Cohen's kappa on supported/unsupported, Spearman on correctness). This is
  one of the strongest lines for the write-up.
* Parse failures retry once, then count as a failed item (never silently dropped).
* **[ASK]** Judge model: a frontier API model (more reliable, costs money per CI run) or a
  local open model via Ollama (free, fits "locally runnable", weaker). My suggestion is
  frontier for the reported numbers, local for the per-PR CI gate, and measure how much
  they agree. That comparison is itself a nice result.

## 5. CI regression gate

Implemented in `gate.py`, configured in `configs/gate.yaml`, wired via `bench gate`.

* Two rule kinds per metric: an absolute **floor** and a **max_drop** vs the committed
  baseline (`baselines/main.json`). `lower_is_better` flips the comparison for latency
  and cost.
* Retrieval metrics are deterministic for a fixed index, so drops are tight (0.02 to 0.03).
  Judge metrics are noisy, so looser (0.05 to 0.10). **[GUESS]** on all numbers.
* **Calibrating thresholds:** run the full eval 5 times on an unchanged main, measure the
  spread of each metric, set max_drop to roughly 2 to 3x that spread.
* Output: a markdown table to stdout and `$GITHUB_STEP_SUMMARY`; nonzero exit on fail.
* Baseline updates are explicit: a PR that intentionally changes quality regenerates
  `baselines/main.json` and the diff shows up in review.
* Cost control: per-PR CI runs retrieval metrics (free, seconds) on every PR, and the
  judge only on PRs labeled `eval:full` or nightly on main. **[GUESS]**

## 6. Results table (what the README will show)

| config | recall@5 | MRR | nDCG@10 | faithfulness | citation acc. | abstention | p95 latency | $/query |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| BM25 only | | | | | | | | |
| dense only | | | | | | | | |
| hybrid (RRF) | | | | | | | | |
| hybrid + rerank | | | | | | | | |

Filled in by running Bench against each Copilot retrieval config. This table is the
main portfolio artifact for parts 1 and 2.

## 7. Later: OpenTelemetry tracing and cost/latency dashboards

Not built yet. The seam already exists:

* `runner.Tracer` protocol with a `NoopTracer` default. Every per-item step runs inside
  `tracer.span(name, attributes)`.
* Later, an `OtelTracer` wraps `opentelemetry.trace.get_tracer("pagerless.bench")` and
  emits spans `bench.retrieve`, `bench.rerank`, `bench.generate`, `bench.judge` with
  attributes following the OTel GenAI semantic conventions (`gen_ai.request.model`,
  `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`), plus a computed `cost_usd`
  from a pricing table.
* Copilot itself emits the same spans, so production traffic and eval runs look alike.
* Export to a local stack: OTel Collector to Jaeger (traces) and Prometheus + Grafana
  (p50/p95 latency, tokens, $ per query, by model and retrieval config). All runs in
  docker compose.
* Latency already flows into the gate today (`retrieval_latency_p95_ms`); cost metrics
  join the gate the same way once tokens are recorded.

Rough cost: about 1 day in week 2 or week 6. Flagging it as the first thing to cut if
Copilot runs late.

## 8. Open questions (all answered; see Resolved at the top)

1. **[ASK]** Corpus: which runbooks? Public postmortems (danluu/post-mortems list, cloud
   status pages) are easy; runbooks are scarcer. Write ~20 synthetic runbooks for common
   systems (Postgres, Kafka, Redis, k8s, nginx)? This blocks the real golden set.
2. **[ASK]** Judge model choice (section 4).
3. **[ASK]** Monorepo for all five parts, or one repo per part? Bench needs to import a
   Copilot retriever adapter, so a monorepo is simpler. **[GUESS]** monorepo.
4. **[ASK]** Hold-out split, yes or no (section 2, step 6).
