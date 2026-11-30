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
             abstain if top rerank score < -2.0  ◄──────────────────────────────┤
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

Retrieval on the pinned corpus (55 docs, 535 chunks) with a **38-query dev set** written
alongside this code (32 answerable, 6 unanswerable; `eval/dev_queries.jsonl`). Bench's
50-item golden set replaces it; until then treat differences of one or two queries
(0.03 to 0.06) as noise, and note the queries were written by someone who had read the
docs, which flatters BM25.

| Config | recall@5 | MRR | nDCG@10 | p50 ms | p95 ms | queries with no hit in top 5 |
|---|---|---|---|---|---|---|
| BM25 | 0.922 | 0.905 | 0.912 | 0.2 | 0.3 | 2/32 |
| Dense (bge-small) | 0.922 | 0.877 | 0.889 | 24 | 41 | 2/32 |
| Hybrid (RRF) | 0.969 | 0.876 | 0.895 | 24 | 30 | 0/32 |
| Hybrid + rerank (MiniLM) | **0.969** | **0.923** | **0.929** | 1279 | 1507 | 0/32 |

- BM25 and dense miss different queries (BM25: "pod keeps restarting", "node reports
  NotReady"; dense: "root disk will run out", "traffic spike from a social media post"),
  so fusion recovers all of them. The reranker then fixes ordering: MRR +0.047 over hybrid.
- Abstention threshold on the top rerank score: at **-2.0** all 6 unanswerable queries are
  caught and 3 of 32 answerable ones are wrongly refused (at -4.0: 4/6 caught, 2/32 lost).
  The default is -2.0, to be recalibrated on the golden set.
- Rerank dominates latency (30 query-passage pairs, up to 512 tokens each, on CPU).
  Fewer candidates or a shorter max length are the levers if this matters for Triage.

Not measured yet: faithfulness, citation accuracy, answer-level abstention rate and $/query
need a configured `ModelClient` for `copilot-answer` and Bench's judge.

Hardware: cloud session, 4 vCPU Intel Xeon @ 2.10 GHz, no GPU. Embedding the corpus took 31 s.
Reproduce: `uv run python -m pagerless_copilot build-index && uv run python -m pagerless_copilot eval`.
