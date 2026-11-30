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
- Abstention threshold **-2.0** on the top rerank score: 10/12 unanswerable questions
  refused, 1/68 answerable ones wrongly refused. Kept as the default.

Earlier dev set (38 queries on 55 docs, PR #4), for reference: hybrid + rerank recall@5
0.969, MRR 0.923; BM25 0.922 / 0.905. `uv run python -m pagerless_copilot eval` still runs it.

Not measured yet: faithfulness, citation accuracy, answer-level abstention rate and $/query.
`bench copilot-answers` measures them once `GEMINI_API_KEY` or `ANTHROPIC_API_KEY` is set.

Hardware: cloud session, 4 vCPU Intel Xeon @ 2.10 GHz, no GPU. Embedding the corpus took 62 s.
Reproduce: `uv run python -m pagerless_copilot build-index && uv run bench copilot-retrieval`.
