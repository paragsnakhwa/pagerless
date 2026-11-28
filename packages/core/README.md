# pagerless-core

Shared contracts. Every other package depends on this one and nothing else in the repo.

| module | what |
|---|---|
| `schemas.py` | `Chunk`, `Citation`, `AnswerWithCitations`, `Incident`, doc id rules |
| `model_client.py` | `ModelClient` protocol, `ChatMessage`, `Completion` |

Doc ids: `runbook-<system>-<topic>` and `pm-<org>-<yyyy-mm>`. Citations render as
`[doc-id#section]`.
