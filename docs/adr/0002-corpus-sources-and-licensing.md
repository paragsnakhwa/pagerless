# 0002: Real, openly licensed corpus pinned to source commits

Date: 2026-11-28. Status: accepted.

## Context
The plan assumed public runbooks are scarce and proposed 15 to 20 LLM-drafted,
hand-edited runbooks. A license check found about 780 openly licensed real
runbooks (Prometheus Operator, Apache-2.0; GitLab.com production, MIT) and several
hundred openly licensed postmortems (Wikitech, CC BY-SA 4.0; mybinder.org, BSD-3;
Rust and Matrix.org blogs). Drafted runbooks would also make the golden set partly
test the drafting model's own phrasing.

## Decision
Use only real text, chosen by hand: 18 runbooks and 100+ postmortems. Each source
is pinned to a git commit (or a wiki revision id), and each file records its URL,
license and attribution in front matter. `manifest.txt` hashes every file, and a
test fails if the corpus drifts from it. Copyrighted postmortems (Cloudflare,
GitHub, Google) and non-derivative licenses (Google SRE books) are excluded.

## Consequences
- Answers cite real public pages anyone can open and verify, and results are reproducible from `sources.toml`.
- No good open runbooks for Kafka or nginx in these sources; those systems are covered only by postmortems.
- Mixed licenses inside `corpus/`: CC BY-SA files must keep that license if redistributed changed.
- Wikitech is unreachable from the cloud sandbox, so `fetch-wikimedia` runs on a local machine.
