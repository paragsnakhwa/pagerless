# Copilot: answers from runbooks, or "not in the docs"

**The problem.** At 3 AM an on-call engineer needs the right runbook section fast, and a
confident wrong answer is worse than no answer.

**What I built.** A search-then-answer service (RAG) over 155 real, openly licensed runbooks
and public postmortems. A question goes through keyword search (BM25) and meaning search
(bge-small embeddings), the two lists are merged (rank fusion), a small cross-encoder model
reorders the top 30 and keeps 5, and a model writes an answer that must cite
`[doc-id#section]`. Code then strips any citation that was not in the retrieved set, and the
service says "not in the docs" when the best match scores too low.

**What the numbers say** (80-question golden set, 68 answerable, 12 deliberately not):

| Setup | MRR | nDCG@10 | Missed |
|---|---|---|---|
| Keyword search (BM25) | 0.94 | 0.93 | 1/68 |
| Meaning search only | 0.90 | 0.86 | 3/68 |
| Both, merged | 0.94 | 0.92 | 1/68 |
| Both + rerank | **0.98** | **0.96** | **0/68** |

- The reranker was the only stage that clearly helped, mostly on questions that need two
  documents (nDCG 0.74 to 0.92). Merging keyword and meaning search without it did nothing
  here, because the questions name distinctive things that keywords already find.
- With Gemini Flash-Lite writing answers: 98.5% of claims were supported by the sources,
  12 of 12 out-of-scope questions were refused, 2 of 68 real ones were wrongly refused, and an
  answer cost $0.0008.

**Honest limits.**
- The questions were drafted with Claude and reviewed by me, against a corpus I chose. BM25
  at 0.92 recall says they are on the easy side for keyword search.
- Answer quality is graded by another Gemini model (same vendor). Checked against my own
  labels on 25 answers it was stricter than me, never more lenient.
- Reranking costs about 1.2 s per question on a laptop-class CPU.

**What I'd do next.** Harder, vaguer questions where meaning search should earn its place,
and a few more runbooks for gaps Triage exposed (TLS, DNS, config rollouts).
