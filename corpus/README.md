# Corpus

Pinned runbooks and public postmortems that Copilot indexes and Bench evaluates against. Every document is real, openly licensed text from a pinned source (no LLM-drafted runbooks; see [ADR 0002](../docs/adr/0002-corpus-sources-and-licensing.md)).

- `runbooks/<doc-id>.md`: ids like `runbook-postgres-long-running-transaction`
- `postmortems/<doc-id>.md`: ids like `pm-mybinder-no-space-left-2018-03`
- `manifest.txt`: one `doc_id<TAB>sha256` per line. Golden sets are only valid against the manifest they were written for.
- `sources.toml`: where each document comes from, pinned to a commit.

## Status

| Source | Type | License | Docs | Chunks |
|---|---|---|---:|---:|
| [prometheus-operator/runbooks](https://github.com/prometheus-operator/runbooks) | runbook | Apache-2.0 | 8 | 29 |
| [gitlab-com/runbooks](https://gitlab.com/gitlab-com/runbooks) | runbook | MIT | 10 | 114 |
| [jupyterhub/mybinder.org-deploy](https://github.com/jupyterhub/mybinder.org-deploy) incident reports | postmortem | BSD-3-Clause | 23 | 234 |
| [Rust blog](https://github.com/rust-lang/blog.rust-lang.org) incident posts | postmortem | MIT OR Apache-2.0 | 9 | 62 |
| [Matrix.org blog](https://github.com/matrix-org/matrix.org) postmortems | postmortem | CC-BY-SA-4.0 | 5 | 96 |
| [Wikitech incident reports](https://wikitech.wikimedia.org/wiki/Incident_status) | postmortem | CC-BY-SA-4.0 | 0 (pending) | |
| **Total** | | | **55** | **535** |

Chunk size, in approximate tokens (chars / 4): median 151, p5 68, p95 407, max 426.

**Postmortems are below the 100+ target until the Wikimedia step runs.** Wikitech is blocked from the cloud sandbox, so `fetch-wikimedia` must run on a machine that can reach it. It adds the 100 newest reports from 2019 on that are at least 1,500 characters long. About 450 incident pages date from 2019 on, some of them redirects.

Runbooks cover Kubernetes (pods, nodes, volumes, CPU throttling, deployments, etcd, node disk), Postgres (long transactions, XID wraparound, unresponsive primary, Patroni), PgBouncer, Redis, Sidekiq, Gitaly, Elasticsearch disk and stuck Helm upgrades. Kafka and nginx, named in the original plan, have no good openly licensed runbooks in these sources.

## Commands

Run these from the repo root.

```bash
uv run python -m pagerless_copilot.ingest build             # re-check out pinned git sources, rewrite docs + manifest
uv run python -m pagerless_copilot.ingest fetch-wikimedia   # add ~100 Wikitech incident reports (needs wikitech.wikimedia.org)
uv run python -m pagerless_copilot.ingest verify            # files match manifest.txt and every doc chunks
uv run python -m pagerless_copilot.ingest stats             # the table above
```

`build` is reproducible: every repo is pinned to a commit, and `tests/ingest/test_corpus.py` fails if a corpus file no longer matches the manifest. Set `PAGERLESS_USER_AGENT` to add contact details to Wikimedia API requests, per their [API etiquette](https://www.mediawiki.org/wiki/API:Etiquette).

## Document format

Each file is Markdown with YAML front matter that carries its provenance:

```yaml
doc_id: runbook-kubernetes-pod-crashlooping
title: Kube Pod Crash Looping
source_url: https://github.com/prometheus-operator/runbooks/blob/<commit>/content/runbooks/kubernetes/KubePodCrashLooping.md
license: Apache-2.0
attribution: prometheus-operator/runbooks contributors
source_repo: https://github.com/prometheus-operator/runbooks.git
source_path: content/runbooks/kubernetes/KubePodCrashLooping.md
source_version: <commit sha, or Wikitech revision id>
published: null            # YYYY-MM-DD for postmortems
```

The body keeps the source's headings, lists and code blocks. Normalization removes HTML comments, static-site shortcodes, images (alt text is kept) and a leading H1, since the title lives in the front matter.

**Doc ids.** Runbook ids are picked by hand in `sources.toml`. Postmortem ids are `pm-<org>-<topic>-<yyyy>-<mm>`, using the publication month. This fits `pm-<org>-<yyyy-mm>` from `pagerless_core`, because the core regex allows hyphens in the org slug. The topic is needed because Wikimedia alone has several incidents in most months. It comes from the file name or title with filler words removed ("postmortem", "incident", month names). Files where that reads badly get a hand-picked id under `[postmortems.ids]`.

## Chunking

`pagerless_copilot.ingest.iter_chunks(corpus_dir)` yields `pagerless_core.Chunk` objects for indexing:

1. Split at Markdown headings, ignoring `#` inside code fences.
2. Merge runs of tiny sections (under 50 tokens) into the next section, so `## Impact\n\nNone.` is not a chunk on its own.
3. Split sections over 400 tokens on paragraph and list blocks. Fenced code stays whole. A short last block (60 tokens or less) is repeated at the start of the next chunk.
4. Split a single block over 400 tokens (such as a long log paste) by lines.

Each chunk's `text` starts with `<title> > <section path>`, so it keeps its context when embedded or matched by BM25 on its own. `section` is a slug of the heading, unique within a document, so citations render as `[doc-id#section]`. Text before the first heading gets `intro`. A split section's chunks share the section anchor and get `chunk_id`s `<doc-id>#<section>-1`, `-2`, and so on.

## Licensing

Each file keeps the license of its source, recorded in its front matter. Copying that text here with attribution is allowed by all five licenses. CC-BY-SA files (Matrix.org and, later, Wikitech) must stay under CC-BY-SA if anyone redistributes changed versions. These files are not covered by the repository's own license.

Considered and left out: [danluu/post-mortems](https://github.com/danluu/post-mortems) (no license, usable as a list of links only); Cloudflare, GitHub and Google postmortems (all rights reserved); the Google SRE books (CC BY-NC-ND, which doesn't allow changes).
