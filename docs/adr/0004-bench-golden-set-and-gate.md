# ADR 0004: Bench golden set, metrics and CI gate

Status: accepted, 2026-11-30

## Context

Every Pagerless component has to be measured against a baseline, and regressions have to
fail CI. CI must not download model weights, the 8 GB Mac can't run heavy evals, and there
is no model API key in the cloud environment yet. Copilot's first numbers came from a
38-query dev set on 55 docs, too small to separate configs (one query = 0.03).

## Decision

- **One golden set file per version** (`packages/bench/data/golden/v1.jsonl`), validated
  against the corpus manifest so renamed or dropped docs fail loudly. 80 items in five
  categories, including 12 unanswerable ones for abstention.
- **Document-level, graded relevance** (3/2/1). Doc ids survive re-chunking; graded labels
  make nDCG meaningful for multi-source questions. Headline metrics: recall@5, MRR, nDCG@10.
- **Pooled relevance judgments.** After the first run, the top 3 docs of every mode were
  reviewed and missing relevant docs added, so no system is penalised for a correct find.
- **Honest provenance.** Items record how they were written; v1 started as `llm_drafted`,
  `reviewed: false`; after my manual review pass on 2026-12-01 (77 accepted, 3 reference answers
  extended) all 80 are `llm_drafted_human_reviewed`, `reviewed: true`.
- **20% held-out test split** per category, reported separately once tuning starts.
- **CI gate on BM25 only.** BM25 needs no weights and builds over the corpus in about a
  second. Floors plus a maximum drop of 0.02 versus a committed baseline. Measured run-to-run
  spread is zero, so the drop is set by granularity (one item = 0.015). Dense, rerank and
  judge runs happen in cloud sessions, and their baselines are committed alongside.
- **Judge through the shared `ModelClient`** (`pagerless_core.AnthropicModelClient`,
  logical name `judge`). Without credentials the answer eval prints SKIPPED and exits 0.

## Consequences

- Retrieval regressions in chunking, tokenisation or BM25 settings fail PRs; the gate test
  shows that removing the chunk title prefix (recall@5 −0.051) is blocked.
- Dense or reranker regressions are not caught per PR. Mitigation: a nightly or labelled
  job with cached weights, once it is worth the CI minutes.
- v1 favours lexical search (questions name distinctive systems), so BM25 looks strong;
  v2 should add paraphrased and vaguer questions.
- The golden set is model-written; until reviewed, numbers carry that caveat.

## Alternatives considered

- Chunk-level labels: more precise but break whenever chunking changes.
- RAGAS or another eval framework: abstracts away the exact metric definitions and edge cases;
  ours are ~130 lines with unit tests.
- Running dense models in CI with a cached Hugging Face directory: breaks the "no model
  downloads in CI" rule and adds minutes per PR for little extra signal today.
