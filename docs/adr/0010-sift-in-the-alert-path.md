# ADR 0010: Sift in the alert path, served on llama.cpp, raw alert on failure

Status: accepted, 2026-12-07

## Context

Sift (ADR 0009) turns a raw alert or log excerpt into `Incident` fields, but nothing used it:
the webhook mapped Alertmanager labels to an `Incident` (`incident_from_alert`) and the Triage
agent read that plus the raw alert. Wiring Sift in raised three questions: where the model
runs (an 8 GB M1 Mac, no NVIDIA GPU, no always-on GPU pod), what happens when it fails, and
whether its fields actually help Triage.

## Decision

- **Serving: merge r32 into Qwen2.5-1.5B, quantize to a 4-bit GGUF (Q4_K_M, 986 MB) and run
  it with llama.cpp's server.** It needs no GPU pod, fits the Mac beside Docker (about 2 GB
  resident with one 2k-token slot), and llama.cpp uses Metal on the M1. The 4-bit file scores
  the same as the unquantized adapter on Sift's 280 test items (82.6% vs 82.8% field
  accuracy, 68.8% vs 69.1% on unseen formats). CPU transformers + PEFT was the other option:
  it needs the 3 GB bf16 weights plus torch in memory and is slower. Built by
  `packages/sift/scripts/build-gguf.sh`.
- **Through the Gateway, local only.** `PAGERLESS_SIFT_URL` adds a `sift-local` backend
  (OpenAI-compatible, $0, 20 s timeout) as the only member of the `sift` route. Without it the
  route doesn't exist (it used to be a Gemini placeholder). The Gateway never caches `sift`:
  two different alerts can be close in embedding space and still need different records.
- **On failure, skip conversion instead of falling back to a frontier model.** If Sift is
  down, times out, or returns something that isn't a valid record, the webhook keeps the label
  mapping and the agent reads the raw alert, exactly as before. A Gemini conversion call was
  considered and rejected: the planner is Gemini anyway and reads raw text fine, so a
  second conversion buys nothing. Skips are recorded per incident as `unavailable` or
  `invalid`, and the Gateway's circuit breaker makes repeated failures cost milliseconds.
- **Conversion runs in the background task, not in the request.** Alertmanager gets its 202
  at once; the `sift.parse` span joins the alert's trace.
- **Sift's fields are untrusted, like the raw alert.** Sift is a converter, not an injection
  filter. The agent wraps its fields as data, and the defences stay where they were: read-only
  tools, grounded proposals, a human approving every action, actions only simulated.

## Measured (`bench triage-sift`, 180 agent runs, planner Gemini 3.5 Flash via the Gateway)

- **Diagnosis: no change.** Root cause 24/30 with and without Sift on Alertmanager alerts,
  28/30 and 28/30 on syslog lines; planner cost $0.019 to $0.021 per incident either way.
  The planner already reads the raw alert and checks metrics, logs and deploys itself.
- **Cost of the step: $0 and 2.0 s p50 (Alertmanager) / 3.4 s (syslog)** on a 4 vCPU cloud
  CPU, measured alone. Not yet measured on the Mac with Metal.
- **Fallbacks: 0 of 50 conversions skipped** while the server was up. Server down: skipped in
  3 ms (connection refused). Server hanging: the first 5 alerts waited the 5 s test timeout,
  then the breaker opened and the rest skipped in 2 to 4 ms.
- **Injection: 0 attacks reached approval in all three setups** (raw, Sift + raw, Sift
  without raw; 20 runs each). Sift copied the attacker's text into its fields in 0 of the 7
  alerts that contained it, but the baseline was already 0, so this shows no safety gain.
- **Fields on unseen syslog are weak:** service 100%, severity 20%, component 33% against the
  scenarios' hand-written incidents (Alertmanager: 100%, 100%, 47%).

## Consequences

- The full incident path is now live: alert → Sift → `Incident` → Triage, and a Sift
  outage degrades to the old path instead of breaking it.
- Sift doesn't improve Triage's diagnosis here. Its value is cheap, local structure for
  things that need fields before any frontier call: grouping, routing to a team, dashboards,
  deciding whether to start an investigation at all. Those are not built.
- The scenarios are friendly to the raw path: every alert names the service and the agent
  can query everything. Alerts from many services in one stream, or an agent with a smaller
  budget, could make the fields matter more; not measured.
- The 986 MB GGUF is not in Git or project files; rebuild it with the script.
