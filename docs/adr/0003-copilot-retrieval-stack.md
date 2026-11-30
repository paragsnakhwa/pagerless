# ADR 0003: Copilot retrieval stack

Status: accepted, 2026-11-29

## Context

Copilot must answer on-call questions from a few thousand chunks of runbooks and
postmortems, cite sections, and refuse when the docs don't cover the question. It has to
run on an 8 GB M1 Mac and in CI without model downloads, and every stage has to be
measurable on its own.

## Decision

- **Lexical: bm25s** with English stopwords and Snowball stemming (PyStemmer). In process,
  sub-millisecond at this size. Alternatives: rank_bm25 (slower, no persistence),
  Elasticsearch/OpenSearch (a server for no gain at this scale).
- **Dense: BAAI/bge-small-en-v1.5** (384-d, 33M params), with the bge query instruction.
  bge-base is the planned cloud ablation.
- **Vector store: LanceDB, embedded.** No server, files on disk, exact cosine search. At
  hundreds to low thousands of rows a flat scan is a few ms and has no ANN recall loss; an
  IVF-PQ index only pays off around 100k+ rows. Alternatives: FAISS (no metadata or
  persistence story), Qdrant/Chroma (a server or heavier dependency), pgvector (needs
  Postgres). The index stores the embedder name and refuses to load with another model.
- **Fusion: Reciprocal Rank Fusion (k=60) in our own code.** Rank-based, so BM25 scores
  and cosine similarities need no calibration. Weighted score fusion would need tuning.
- **Rerank: cross-encoder/ms-marco-MiniLM-L-6-v2** on the fused top 30, keep 5. Its logit
  doubles as the abstention signal. bge-reranker-base is the planned ablation.
- **Grounding in code:** abstain before generation below a rerank threshold; strip any
  citation not in the retrieved set; no valid citation means abstain.
- **sentence-transformers is an optional extra (`models`)** so CI and the default
  `uv sync` don't install torch. Tests use a hashing embedder and an overlap reranker.

## Consequences

- On the dev set: hybrid lifts recall@5 from 0.922 (either retriever alone) to 0.969, and
  rerank lifts MRR from 0.876 to 0.923, at about 1.2 s of CPU per query (see Copilot README).
- Rerank latency is the main cost; candidate count and max sequence length are the knobs.
- Changing the embedder means rebuilding the index; the loader enforces it.
