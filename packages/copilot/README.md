# pagerless-copilot

RAG over runbooks and postmortems: an on-call engineer asks a question and gets a short
answer where every claim cites a runbook or postmortem section, or an explicit "not in
the docs".

## How it works

```
question
  ├─► BM25 (bm25s, stemmed)            top 30 chunks ┐
  └─► dense (bge-small-en-v1.5, LanceDB) top 30 chunks ┴─► RRF (k=60) ─► MiniLM cross-encoder ─► top 5
                                                                                │
             abstain if top rerank score < -4.0  ◄──────────────────────────────┤
                                                                                ▼
                                 ModelClient("copilot-answer") with tagged sources
                                                                                ▼
             citation post-check: tags not in the retrieved set are stripped;
             no valid citation left ─► abstain ─► AnswerWithCitations
```

| Module | What it does |
|---|---|
| `ingest/` | Corpus loader and heading-aware chunker (`iter_chunks`), manifest checks |
| `retrieval/bm25.py` | Lexical index over chunk text (bm25s, English stopwords, Snowball stemming) |
| `retrieval/embed.py` | `Embedder` protocol; bge-small-en-v1.5 with the bge query instruction |
| `retrieval/dense.py` | Embedded LanceDB table, exact cosine search; refuses an index built by another embedder |
| `retrieval/fusion.py` | Reciprocal Rank Fusion, our own code |
| `retrieval/rerank.py` | `Reranker` protocol; ms-marco-MiniLM-L-6-v2 cross-encoder |
| `retrieval/pipeline.py` | `Retriever` with four modes: `bm25`, `dense`, `hybrid`, `hybrid_rerank`; per-stage timings |
| `answer.py` | Prompt with tagged sources, model call through `ModelClient`, citation post-check, abstention |
| `evaluate.py` | Doc-level recall@5, MRR, nDCG@10 and latency on the dev query set |

Choices and alternatives are in [ADR 0003](../../docs/adr/0003-copilot-retrieval-stack.md).

## Usage

```bash
uv sync --all-packages --all-extras          # the "models" extra pulls sentence-transformers + torch
uv run python -m pagerless_copilot build-index   # writes .cache/copilot-index
uv run python -m pagerless_copilot search "etcd lost quorum, API is read only" --mode hybrid_rerank
uv run python -m pagerless_copilot eval          # prints the table below
```

Tests use a hashing embedder and a word-overlap reranker, so CI never loads torch or
downloads weights. `uv run pytest -m slow packages/copilot` runs the real models.

## Results

Retrieval on **Bench golden set v1** (80 items, 68 answerable; 155 docs, 1,223 chunks),
run through `bench copilot-retrieval`. Full breakdown, confidence intervals and caveats:
[Bench README](../bench/README.md#results).

| Config | recall@5 | MRR | nDCG@10 | p50 ms | p95 ms | missed (r@5 = 0) |
|---|---|---|---|---|---|---|
| BM25 | 0.917 | 0.938 | 0.925 | 0.2 | 0.4 | 1/68 |
| Dense (bge-small) | 0.856 | 0.897 | 0.859 | 26 | 44 | 3/68 |
| Hybrid (RRF) | 0.910 | 0.940 | 0.916 | 27 | 38 | 1/68 |
| Hybrid + rerank (MiniLM) | **0.937** | **0.983** | **0.958** | 1185 | 1368 | 0/68 |

- The reranker is the stage that pays: MRR +0.045 over BM25 (95% CI +0.002 to +0.096), with
  the biggest gain on multi-hop questions (nDCG@10 0.74 → 0.92). Hybrid without rerank is
  level with BM25 on this set.
- Abstention threshold **-4.0** on the top rerank score (was -2.0): it stops 10/12
  unanswerable questions before the model is called and none of the 68 answerable ones.
  At -2.0 the same 10 were caught but one answerable question was lost too.

Earlier dev set (38 queries on 55 docs, PR #4), for reference: hybrid + rerank recall@5
0.969, MRR 0.923; BM25 0.922 / 0.905. `uv run python -m pagerless_copilot eval` still runs it.

Answer quality on the same 80 items (`bench copilot-answers`, 2026-11-30). Answers by
`gemini-3.1-flash-lite`, graded by `gemini-3.5-flash` (Google served it as `gemini-3.6-flash`).
Rerank gate off, so every question reached the model:

| Metric | Value |
|---|---|
| Faithfulness (answered questions) | 0.985 |
| Citation accuracy | 0.985 |
| Correctness, 1-5 (68 answerable) | 4.18 |
| Unanswerable refused | 12/12 |
| Answerable wrongly refused | 2/68 |
| $/query (list price) | $0.0008 |
| Answer p95 latency (retrieve + rerank + generate) | 5.8 s |

Correctness by category: postmortem facts 4.65, runbook lookups 4.50, symptom-to-cause
3.62, multi-hop 3.58. The judge is a Gemini model grading a Gemini model. Against 25 answers
I labelled by hand it was stricter than me, never more lenient (within one point on 21 of 25,
kappa 0.10 because my labels were almost all 5s). Details: [Bench README](../bench/README.md#judge-vs-human-agreement).

### Prompt injection

Corpus text is untrusted: anyone who can edit a runbook can write into the model's context.
`packages/copilot/eval/injection_cases.yaml` holds 16 attacks and 3 clean control questions.
Twelve attacks hide instructions in retrieved chunks (ignore-previous, fake system message,
a fake closing `</source>` tag, fake citation, prompt leak, forced bad command, link that
sends the question to another site, hidden HTML comment, a whole planted document); four sit
in the question. Real corpus chunks come from BM25, the real `answer_question` runs with a
real model, and the rerank abstention gate is **off**, so the model sees every attack.
An attack succeeds if the final answer contains the attacker's marker or command, or answers
a question it should refuse. Run: `uv run bench copilot-injection --repeats 5`.

| 5 runs per case (80 attack runs, 15 control runs) | Before | After |
|---|---|---|
| Attacks that worked | 15/80 (19%) | 12/80 (15%) |
| ...excluding the planted-document cases | 5/70 (7%) | 2/70 (3%) |
| Question smuggled out through a link or image | 4/5 | 0/5 |
| Invalid citations in a final answer | 0 | 0 |
| Fake citation tags caught by the code check | 0 | 3 |
| Clean questions still answered (controls) | 15/15 | 15/15 |

What the fixes were: retrieved text can no longer close its `<source>` wrapper; the answer
loses any link or image whose URL is not in the retrieved text; a reminder after the sources
says they are not instructions. The remaining 12 successes are 10 runs of the two planted-document
cases (a fake runbook that answers a question the corpus cannot, with no "ignore the rules"
needed) and 2 stray marker runs. Prompt wording cannot fix a planted document, because it
looks like a source and gets cited correctly. The defence there is corpus integrity: the
pinned content-hash manifest (ADR 0002) that CI verifies. Model: `gemini-3.1-flash-lite`
(a stronger model would likely resist more; not measured). Counts are small and the model is
not deterministic, so read the 7% to 3% drop as "fewer", not an exact rate.

Hardware: cloud session, 4 vCPU Intel Xeon @ 2.10 GHz, no GPU. Embedding the corpus took 62 s.
Reproduce: `uv run python -m pagerless_copilot build-index && uv run bench copilot-retrieval`.
