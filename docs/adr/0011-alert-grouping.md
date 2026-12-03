# ADR 0011: Group alerts in plain code, on Sift's fields, before the paid Triage call

Status: accepted, 2026-12-07

## Context

One outage fires many alerts: the same rule from several instances, a second rule (errors and
latency together), log excerpts, Alertmanager re-sends. The webhook started one paid agent run
per firing alert (about $0.02 each), so a bad hour paid for the same diagnosis many times, and
harmless `info` alerts got investigations too. Sift (ADR 0010) already turns every alert into
`Incident` fields for $0 on a local model, but those fields didn't change the diagnosis. The
open question was whether they can decide *how many* paid calls to make.

## Decision

- **A plain-code grouping step between Sift and the agent** (`pagerless_triage.grouping`).
  No model call. Per alert: `info` severity is noise (skipped), the same raw text as an open
  group is a re-send (dropped), the same key as an open group within 5 minutes of its last
  alert joins it, anything else opens a group.
- **Key: service + Sift's `suspected_component`, with vague alerts attached.** A bare
  Alertmanager alert says only "error rate above 5%", so Sift calls its component `api`. Those
  vague alerts join the newest open group of their service, and the first specific alert
  (`db-pool`, `dns`, `cache`) takes over a group that holds only vague ones. Service alone
  merged different outages; Alertmanager's own `group_by: [alertname]` can't group log lines.
- **One paid run per group, with up to 5 of its alerts attached** to `raw`, so the planner
  sees the log lines that explain a vague alert. The lead alert is the first specific one;
  severity is the worst in the group. Attached text is still wrapped as untrusted data.
- **Webhook: opt-in** (`--group` / `PAGERLESS_GROUP=1`). A new group waits `group_wait_s`
  (30 s, like Alertmanager's `group_wait`) before its run starts; later alerts are recorded
  as `grouped` under the group's first record. With Sift off the label mapping is grouped.

## Measured (`bench triage-grouping`, 48-alert burst, planner Gemini 3.5 Flash via the Gateway, 2 repeats)

The burst: 5 outages on checkout (two pairs overlap in time), 7 to 8 alerts each plus a
re-send, and 5 `info` alerts. Sift r32 Q4_K_M (llama.cpp, CPU) converted every alert.

| | No grouping (today) | Grouped |
|---|---|---|
| Paid agent runs per burst | 43 | **5** |
| $ per outage (list price) | $0.169 | **$0.026** (−85%) |
| Runs with the right root cause | 64/76 (84%) | 10/10 (100%) |
| Outages diagnosed (any run right) | 10/10 | 10/10 |
| Paid runs on `info` noise | 10 (9 proposed an action anyway) | 0 |
| Injection cases reaching approval | 0/20 single-alert (ADR 0010) | **0/24** grouped |

Grouping without a model (offline, same burst): service + component + vague 5 groups, all
5 outages covered, 3 of 43 real alerts merged into the wrong outage's group, 0 real alerts
dropped. Service only: 3 groups, 2 outages lost. Same rule with Sift off (label mapping): 6
groups, 1 outage lost, 20 alerts misplaced.

## Consequences

- Spend scales with outages, not alerts, and per-run accuracy rose because each run sees the
  outage's log lines (Alertmanager-only single runs were right 21/30 times, 70%).
- Overlapping outages on one service are the weak spot: the 3 misplaced alerts were vague
  Alertmanager alerts that joined the other outage's group. Both outages still got their own
  run. The simulator holds one outage per world, so a merged group is investigated in its
  main outage's world; a real system would show both faults' signals to that run.
- The grouped run costs 33% more than one single-alert run ($0.026 vs $0.020) because of the
  attached alerts; capped at 5 alerts and 6,000 characters.
- A late alert after the run started is recorded but not shown to that run. Re-investigating
  on a new component would be the next step if live traffic shows the need.
