# Corpus

Pinned runbooks and public postmortems that Copilot indexes and Bench evaluates against.

- `runbooks/<doc-id>.md`, ids like `runbook-postgres-connection-exhaustion`
- `postmortems/<doc-id>.md`, ids like `pm-github-2018-10`
- `manifest.txt`: one `doc_id<TAB>sha256` per line. Golden sets are only valid against
  the manifest they were written for.

Status: empty. The corpus work fills this directory.
