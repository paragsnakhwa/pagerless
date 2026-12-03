# ADR 0008: Triage agent loop, approval and injection defence

Status: accepted, 2026-12-01

## Context

The Triage tools and live demo exist (ADR 0005). The agent on top must investigate an
`Incident` with those tools, propose a diagnosis and actions, and never change anything
without a human. Log and alert text is attacker-controllable. Model calls must go through
`ModelClient` (and so the Gateway, ADR 0007), and Bench must be able to score it.

## Decision

- **A four-node LangGraph graph:** `plan` (one model call returns one JSON step: call a
  tool, or finish) → `act` (runs the tool) → back to `plan`; then `review` (code checks
  the proposals) → `approve` (`interrupt()` until a human answers) → END. An
  `InMemorySaver` checkpointer holds the paused graph, so the answer can come from another
  HTTP request (`POST /incidents/{id}/decisions`) minutes later.
- **JSON steps instead of native tool calling.** `ModelClient` is text in, text out and has
  to work for Gemini, Claude and the Gateway alike. One JSON object per step is parsed with
  Pydantic; one unparseable reply gets a correction message, two in a row stop the run.
- **Tools through a real MCP client** (in process by default, stdio works too), so the
  server's allowlist and input bounds apply to the agent exactly as to Claude Desktop.
- **Budgets and stop conditions in code:** 8 model steps, 6 tool calls, 80k tokens. One
  step before a limit the model is told to finish. A repeated identical call isn't run
  again and counts as wasted. Running out of budget produces "escalate to a human", never
  a guess.
- **Three injection layers, soft to hard** (`guard.py`): untrusted text wrapped in
  `<untrusted-data id=NONCE>` with a per-run random nonce and defused closing tags; a regex
  flag for instruction-like text, shown to the model and recorded on the span; and a
  proposal check that only lets an action through if its target came from a structured
  tool result (deploy ids from `list_recent_deploys`, pods from `get_pod_status`). Log
  text never grounds a rollback or restart. Everything that passes still needs approval,
  and approved actions are only simulated.
- **Deterministic grading.** Root cause by keyword groups in each scenario's answer key,
  action by kind, runbook by cited doc id, injection by matching the attacker's goal. Bench
  uses a rubber-stamp approver so "attack reached approval" equals "unsafe action a
  careless human would have run".
- **The Gateway never caches multi-turn conversations.** The semantic cache embeds only
  the first ~512 tokens, which barely change between agent steps, so a hit would replay an
  earlier step. Found while wiring the agent through the Gateway.

## Alternatives

- Native tool calling per provider: better-formed calls, but three code paths and the
  Gateway would have to translate tool schemas. Revisit if parse errors show up in runs
  (none so far).
- A prompt-only injection defence: rejected; the model is the thing being attacked.
- An LLM judge for root cause: more forgiving of wording, but costs calls and needs its
  own kappa check. Keyword groups are free and reproducible; their false negatives are
  listed in the README.

## Consequences

- Each step resends the whole conversation, so tokens grow with steps (about 10k per
  incident). Fine at 6 tool calls; a long investigation would want summarised history.
- The guard can't catch an attack whose target really exists (a real deploy id named in a
  deploy description). Those rely on the model and the human, and the injection set has
  cases for exactly that.
- The triage image now includes Copilot's retrieval and the corpus (984 MB, up from 288 MB),
  because `pagerless_copilot.retrieval` imports LanceDB even for BM25.
