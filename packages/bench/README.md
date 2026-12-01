# pagerless-bench

Eval harness for Pagerless. It answers one question on every change: did quality get worse,
and what did it cost? Today it scores Copilot (retrieval on every PR, judged answers when an
API key is configured); Triage, Sift and Gateway runners plug into the same schema, gate and
report format later.

Decision record: [ADR 0004](../../docs/adr/0004-bench-golden-set-and-gate.md).

## How it works

```
golden set v1 (80 items) ──► runner ──► Copilot retrieval (bm25 | dense | hybrid | hybrid_rerank)
        │                       │            chunks → doc ids (first occurrence), depth 30
        │                       ▼
        │                 metrics: recall@k, MRR, nDCG@k (graded), hit@k, latency
        │                       ▼
        │                 run JSON ──► gate (floor + max drop vs committed baseline) ──► CI
        │
        └──► answers: retrieve → Copilot answer ("copilot-answer") → claim-level judge ("judge")
                      faithfulness, citation accuracy, correctness, abstention, $/query
```

| Module | What it does |
|---|---|
| `schema.py` | `GoldenItem` (graded sources, category, dev/test split, provenance), loader that reports every problem at once and checks doc ids against the corpus manifest |
| `metrics.py` | recall / precision / hit rate @k, MRR, nDCG@k with exponential gain |
| `runner.py` | Retrieval eval loop over a `Retriever` protocol, tracing seam (`Tracer`), `RunReport` JSON |
| `copilot.py` | Copilot adapter, per-category and per-split breakdowns, abstention-threshold sweep, judged-answer runner |
| `judge.py` | Claim-level judge prompt, verdict parsing with one retry, faithfulness / citation scores |
| `gate.py` | Floor and max-drop rules, lower-is-better for latency and cost, markdown report |
| `cli.py` | `bench validate`, `bench copilot-retrieval`, `bench copilot-answers`, `bench gate` |

## Golden set v1

`data/golden/v1.jsonl`, written against the 155-doc corpus (`corpus/manifest.txt`).

| Category | Items | What it tests |
|---|---:|---|
| runbook_lookup | 20 | "How do I…" questions answered by one runbook |
| postmortem_fact | 20 | Facts from one postmortem |
| symptom_to_cause | 16 | Alert text or symptoms in, past causes and runbooks out |
| multi_hop | 12 | Needs 2+ documents (for example, two incidents with a shared cause) |
| unanswerable | 12 | Near-miss topics the corpus doesn't cover (RabbitMQ, Vault, DynamoDB…), to measure abstention |

- **Graded relevance:** 3 = primary source, 2 = strongly supporting, 1 = tangential.
- **Split:** every fifth item per category is `test` (15 items, 13 answerable). Nothing has
  been tuned on either split yet; report both once tuning starts.
- **Provenance: all 80 items are `llm_drafted_human_reviewed`, `reviewed: true`.** Items were
  initially drafted from the source documents with every doc id and reference answer checked
  against the source text, then manually reviewed across all 80 items (2026-12-01): 77 accepted
  as written and 3 reference answers extended (`rl-patroni-drain`: keep the target replica from being
  promoted to primary; `rl-pg-trace-txn`: terminate the backend when the transaction is many
  short queries; `rl-xid-first-step`: manual vacuum and more autovacuum workers). Questions
  were not changed. The 3 additions come from the runbooks, so retrieval metrics are unchanged.
- **Pooling:** after a first run, the top 3 documents of every mode were reviewed for each
  item, and 13 genuinely relevant documents that the first draft missed were added to 8
  items (marked in `provenance.notes`). This is the TREC pooling method; it stops a system
  from being penalised for finding a correct document the author forgot.

## Results

Retrieval on golden set v1: 68 answerable items, 155 docs / 1,223 chunks, document-level
metrics, each mode ranks 30 chunks.

| Config | recall@5 | MRR | nDCG@10 | hit@5 | p50 ms | p95 ms | missed (no relevant doc in top 5) |
|---|---|---|---|---|---|---|---|
| BM25 | 0.917 | 0.938 | 0.925 | 0.985 | 0.2 | 0.4 | 1/68 |
| Dense (bge-small) | 0.856 | 0.897 | 0.859 | 0.956 | 26 | 44 | 3/68 |
| Hybrid (RRF) | 0.910 | 0.940 | 0.916 | 0.985 | 27 | 38 | 1/68 |
| Hybrid + rerank (MiniLM) | **0.937** | **0.983** | **0.958** | **1.000** | 1,185 | 1,368 | 0/68 |

By category, recall@5 / nDCG@10:

| Category | n | BM25 | Dense | Hybrid | Hybrid + rerank |
|---|---|---|---|---|---|
| multi_hop | 12 | 0.70 / 0.74 | 0.71 / 0.76 | 0.74 / 0.80 | **0.84 / 0.92** |
| postmortem_fact | 20 | 1.00 / 0.97 | 1.00 / 0.93 | 1.00 / 0.98 | 1.00 / 1.00 |
| runbook_lookup | 20 | 0.95 / 0.96 | 0.90 / 0.91 | 0.97 / 0.95 | 0.97 / 0.96 |
| symptom_to_cause | 16 | 0.94 / 0.96 | 0.73 / 0.78 | 0.84 / 0.88 | 0.89 / 0.93 |

What the numbers say:

- **The reranker is the only stage that clearly helps.** Against BM25, hybrid + rerank lifts
  MRR by +0.045 (paired bootstrap 95% CI +0.002 to +0.096) and nDCG@10 by +0.033 (CI −0.003
  to +0.076). The recall@5 gain (+0.020) is inside the noise (CI −0.020 to +0.066). Its gain
  is concentrated in multi-hop questions (nDCG 0.74 → 0.92) and it is the only config that
  finds a relevant doc for every item.
- **Hybrid without rerank is no better than BM25 here** (recall@5 −0.007, CI −0.047 to
  +0.029). The questions name distinctive things (Kyverno, Rustup, "papal announcement"), so
  keywords win. Dense alone is weakest on symptom-style questions (0.73 recall@5), which is
  why it is never used alone.
- **Abstention threshold:** on the reranker's top score, −2.0 refuses 10 of 12 unanswerable
  questions and 1 of 68 answerable ones. The default is now −4.0, which catches the same 10
  and none of the answerable ones (see "Judged answers" below). The two it misses
  look close to real content: "CockroachDB unavailable ranges after losing a node" (top hit:
  the Postgres primary runbook, −0.79) and "root cause of the AWS us-east-1 outage" (−0.69).
  0.0 catches 12/12 but refuses 10% of answerable questions.
- **Run-to-run spread is zero** for quality metrics: two full runs gave identical numbers
  (fixed corpus, golden set and models; CPU inference). Latency varies by about 10–15%.

How this compares with the earlier 38-query dev set on 55 docs (PR #4): hybrid + rerank
went from recall@5 0.969 / MRR 0.923 to 0.937 / 0.983; BM25 from 0.922 / 0.905 to 0.917 /
0.938. The corpus tripled and the questions changed, so this is not a like-for-like
comparison; the dev set had 32 answerable queries, and one query there is worth 0.03.

**CI gate:** every PR runs BM25 on the full golden set (about 2 s, no model downloads) and
compares with `baselines/copilot-bm25.json` using `configs/copilot-retrieval.yaml`: floors of
0.85 and a maximum drop of 0.02 on recall@5, MRR and nDCG@10. Because the spread is zero,
the drop limit is set by granularity: one item losing its only relevant doc costs 1/68 =
0.015, so the gate tolerates one and fails on two. **Deliberate regression it blocks**
(`tests/test_golden_v1.py`): removing the title line the chunker prefixes to every chunk
drops BM25 recall@5 to 0.866 (−0.051), MRR to 0.882 (−0.056) and nDCG@10 to 0.872 (−0.053),
and the gate fails.

### Judged answers

One full run on all 80 items (2026-11-30): hybrid + rerank retrieval, answers by
`gemini-3.1-flash-lite`, claim-level judge `gemini-3.5-flash` (Google served it as
`gemini-3.6-flash`), rerank gate off so every question reached the model.

| Metric | Value |
|---|---|
| Faithfulness (answered questions) | 0.985 |
| Citation accuracy | 0.985 |
| Correctness, mean of 1-5, 68 answerable | 4.18 |
| Abstention on 12 unanswerable | 12/12 |
| False abstention on 68 answerable | 2/68 (0.029) |
| Answer $/query at list price | $0.0008 |
| Answer p95 latency | 5.8 s |
| Judge tokens for the run | 142k in, 38k out (about $0.56 at `gemini-3.5-flash` list price; the served model has no listed price, so Bench does not report a judge $ metric) |

Correctness by category: postmortem_fact 4.65, runbook_lookup 4.50, symptom_to_cause 3.62,
multi_hop 3.58. The two false abstentions: `sc-api-readonly` (the model said it could not
answer) and `mh-matrix-maintenance` (every citation was dropped as not in the retrieved set).

Abstention sweep, replayed from the same run with no new calls:

| Rerank threshold | Unanswerable refused | Answerable wrongly refused | Correctness |
|---|---|---|---|
| off | 1.000 | 0.029 | 4.18 |
| −4.0 (new default) | 1.000 | 0.029 | 4.18 |
| −3.0 | 1.000 | 0.044 | 4.12 |
| −2.0 (old default) | 1.000 | 0.044 | 4.12 |
| −1.0 | 1.000 | 0.074 | 4.07 |
| 0.0 | 1.000 | 0.118 | 3.90 |

The model refuses all 12 unanswerable questions without any help, so the gate adds no
answer-level safety on this set; it saves the model call for the 10 whose top score is below
−4.0 and acts as a second line of defence if the model drifts. Any threshold from −6.0 to
−4.0 gives the same result. The lowest top score among answerable questions is −3.28, so
−4.0 has a thin margin, and 12 unanswerable questions is a small sample.

**Caveats.** The judge and the answerer are both Gemini models, so same-vendor leniency is
possible; judge–human agreement is measured on 25 answers (next section). Faithfulness and
citation accuracy are over answered questions only (66 of 80). One run, so no run-to-run spread
for the judged metrics. Free tier allowed only 20 judge requests per day on the judge model, so
this run was finished on prepaid credit.

### Judge vs human agreement

I hand-labelled 25 of the 80 answers (correctness 1–5, faithful yes/no, abstained yes/no);
6 runbook, 6 postmortem, 5 symptom→cause, 4 multi-hop, 4
unanswerable. Compared with the `gemini-3.5-flash` judge on the same answers:

| Measure | Value |
|---|---|
| Correctness exact match | 19/25 |
| Correctness within 1 point | 21/25 |
| Mean correctness, human / judge | 4.92 / 4.44 |
| Judge lower / higher than human | 6 / 0 |
| Spearman | 0.42 |
| Cohen's kappa, 1–5 exact | 0.10 |
| Faithfulness agreement | 25/25 (human 0 unfaithful, judge 0 unfaithful) |
| Abstention agreement | 24/25 (kappa 0.86) |

**Read this with its limits.** The human labels are 24 fives and one 3, so there is almost
nothing to rank. Exact-match 19/25 looks fine, but a judge that always said 5 would score
24/25, so the 0.10 kappa is the honest number for the 1–5 scale. Faithfulness cannot be
tested either: neither side found an unfaithful answer, so 25/25 only shows the judge is not
flagging things the human accepts. Abstention (5 human, 4 judge) is the one clean signal.
The judge is never more generous than the human (6 lower, 0 higher), which fits the worry
that a same-vendor judge would be lenient: it is stricter, not lenient. Treat the 1–5
correctness as a stricter-than-human reading, not as a number validated against human
judgement.

Disagreements (human → judge): `sc-no-space-launches` 3 → 2 (answer only says to cordon the
node and check node age, misses the filling-filesystem cause; both agree it is weak, the
judge is one point harsher); `mh-event-surges` 5 → 4; `sc-wdqs-deadlock` 5 → 2 and
`rl-pgbouncer-pool` 5 → 2 (the judge wants the reference's specific root cause or section,
whereas I accepted a different valid cause or runbook section that the answer cited);
`mh-disk-full` 5 → 3 (reference lists docs.rs and Gerrit postmortems that were not in the
retrieved context); `mh-search-decom` human abstained and gave 5, judge saw an answer and
gave 3 (the answer named the incident and said the runbook is not in the sources, a partial
abstention). Most of the gap looks like the judge scoring against the reference answer's exact
content while the human accepted valid alternatives, mainly on symptom→cause and multi-hop.
To get a usable kappa the next labelled batch should oversample answers the judge scored 1–3
(19 of the 68 answerable are below 4) and the 2 false abstentions.

Reproduce with no model calls: `uv run bench judge-agreement --labels packages/bench/data/human/answer-labels.json --run packages/bench/data/human/judge-scores-25.json`
(judge scores for those 25, taken from the 2026-11-30 judged run).

### Second judge (Gemma, a different model family)

The first judge is Gemini grading Gemini answers. To check whether it shares the answerer's
blind spots, the same 80 saved answers and their retrieved context (the 2026-11-30 run with
the −4.0 rerank gate, the one the 25 human labels came from) were re-graded with the same
prompt by **Gemma 4 31B** (`gemma-4-31b-it`), Google's open-weights model family, and by
plain rules that use no model. No new answers were generated.

```
saved answers + contexts ──► judge 1: gemini-3.5-flash (from the run)  ─┐
                         ├─► judge 2: gemma-4-31b-it  (same prompt)    ─┼─► agreement
                         └─► rules: refusal phrases, citation ids,      ─┘
                                    reference-word overlap
```

| Agreement on 80 answers | Gemma vs Gemini judge |
|---|---|
| Correctness exact / within 1 point | 64/80 / 79/80 |
| Correctness kappa (1-5) / Spearman | **0.64** / 0.89 |
| Mean correctness, 68 answerable | 4.07 vs 4.12 (Gemma 9 lower, 7 higher) |
| Refused or not, kappa | 0.96 |
| Answers with an unsupported claim | Gemma 6, Gemini 1 |
| Faithfulness, 66 answered | 0.977 vs 1.000 |

| Plain rules (no model) | Result |
|---|---|
| Refusal phrase or gate abstention vs Gemini / Gemma judge | 79/80 (kappa 0.96) / 78/80 (0.92) |
| Every `[doc-id]` cited is in the retrieved set | 80/80 (Copilot's post-check enforces this) |
| Reference-word overlap vs judge correctness, Spearman | 0.66 (Gemini) / 0.63 (Gemma) |

| On the 25 hand-labelled answers | Gemini judge | Gemma judge |
|---|---|---|
| Correctness within 1 point of me | 21/25 | 20/25 |
| Correctness kappa (1-5) | 0.10 | 0.18 |
| Lower / higher than me | 6 / 0 | 7 / 0 |
| Refused or not, kappa | 0.86 | 0.86 |

What it says:
- **The two judges agree well with each other** (kappa 0.64, within one point on 79 of 80),
  far better than either agrees with my labels. Both are stricter than me, never more lenient.
- **Gemma is stricter on faithfulness.** It flagged an unsupported claim in 5 answers the
  Gemini judge passed. Two read as real misses on inspection: `mh-switchover` says an
  incident happened "during" a switchover where the source says a pre-switchover task, and
  `sc-temp-user` suggests a restart that the source shows did not help. So the Gemini judge's
  100% faithfulness on this run is probably too generous; about 97.7% is the more cautious figure.
- **The rules back the judges where rules can work.** Refusal detection matches both judges
  on 78-79 of 80. Word overlap with the reference tracks judge correctness (Spearman about
  0.65), so the judges are not scoring at random, but overlap is too crude to replace them.

**Limits.** Gemma is a different model family but the same vendor (Google); a judge from
another company (Claude, GPT) was not possible with the keys available, so same-vendor
judging remains a limit. One run per judge. Gemma has no listed API price and was free
here; it thinks before answering, so a full pass took about 40 minutes at 4 in parallel
(142k input, 177k output tokens, mostly thinking).

Reproduce (reuses the saved Gemma verdicts; delete the output file to call the model again):
`uv run bench second-judge --run packages/bench/results/judged-run-2026-11-30.json --labels packages/bench/data/human/answer-labels.json --out packages/bench/results/second-judge-gemma.json`

Hardware: cloud session, 4 vCPU Intel Xeon @ 2.10 GHz, no GPU. Building the index (embedding
1,223 chunks) took 62 s; a full four-mode run takes about 110 s, almost all of it reranking.

## Usage

Run from the repo root.

```bash
uv run bench validate --corpus-manifest corpus/manifest.txt     # schema + doc ids + coverage

# What CI runs (no models): BM25, then the gate
uv run bench copilot-retrieval --modes bm25 --out-dir runs
uv run bench gate --run runs/copilot-bm25.json \
  --baseline packages/bench/baselines/copilot-bm25.json \
  --config packages/bench/configs/copilot-retrieval.yaml

# Full comparison (the table above); needs the models extra and a built index
uv sync --all-packages --all-extras
uv run python -m pagerless_copilot build-index
uv run bench copilot-retrieval --out-dir runs

# Judged answers: needs GEMINI_API_KEY or ANTHROPIC_API_KEY, skips cleanly without either
uv run bench copilot-answers --limit 10 --out runs/copilot-answers.json
# Threshold off: every item reaches the model, then the run is replayed at other thresholds
uv run bench copilot-answers --min-rerank-score none --out runs/copilot-answers-ungated.json
```

**Model API key.** Answers and the judge go through `pagerless_core.routing.RoutedModelClient`
with logical names `copilot-answer` and `judge`. The model id's prefix picks the provider
(`gemini-*` or `claude-*`), so switching is config, not code (ADR 0006):

| Key set | copilot-answer | judge |
|---|---|---|
| `GEMINI_API_KEY` only | `gemini-3.1-flash-lite` | `gemini-3.5-flash` |
| `ANTHROPIC_API_KEY` | `claude-opus-5-5` | `claude-opus-5-5` |

`PAGERLESS_PROVIDER=gemini|anthropic` picks a table when both keys exist; a single route is
overridden with `PAGERLESS_MODEL_JUDGE=claude-opus-5-5` (or `PAGERLESS_MODEL_COPILOT_ANSWER`).
The Gemini client spaces requests to `PAGERLESS_GEMINI_RPM` (default 10) and retries 429/5xx
with backoff; a used-up daily quota stops the run with `QuotaExhaustedError`. Cost uses paid
list prices even on the free tier, so numbers compare across providers. Every run records
the routes in its `run_id` and the served model on each item. When the Gateway lands, the
route table moves there.

**Updating a baseline** is an explicit act: a PR that intentionally changes retrieval quality
regenerates `baselines/copilot-<mode>.json`, and the diff shows which items moved.

## Open items

- A judge from another vendor (Claude or GPT) when a key is available; today both judges are Google models.
- A second hand-labelling batch that oversamples judge scores of 1–3 (the first 25 were
  almost all 5s, kappa 0.10 on the 1–5 scale, no unfaithful answers to test), and repeat the
  judged run once to get its spread.
- Grow toward harder, less keyword-friendly questions; BM25 at 0.917 suggests v1 is easy for
  lexical search.
