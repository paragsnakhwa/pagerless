# 0001: Monorepo with shared contracts in pagerless-core

Date: 2026-11-28. Status: accepted.

## Context
Five parts (Copilot, Bench, Triage, Sift, Gateway) exchange chunks, citations, incidents
and model calls. Bench imports Copilot's retriever; Triage calls Copilot; all of them
call models.

## Decision
One repository, a uv workspace with one package per part under `packages/`. Shared types
and the `ModelClient` protocol live in `pagerless-core`, which depends on nothing else in
the repo. Packages may depend on `core` and on each other only along the data flow.

## Consequences
- One CI run checks every contract change against every consumer.
- Doc ids are stable across re-chunking, so golden sets survive chunker changes.
- Packages cannot be versioned independently; acceptable at this repository's scale since all services release together.
