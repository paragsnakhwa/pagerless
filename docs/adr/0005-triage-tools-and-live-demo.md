# ADR 0005: Triage tools, two backends, and the live demo

Status: accepted, 2026-11-30

## Context

Triage needs read-only tools an agent can call, results Bench can score repeatably, and a
live demo where a real alert flows end to end (PLAN.md, "Live demo"). The demo has to fit
an 8 GB Mac next to other work, and there is no model API key yet, so the tools must be
useful and testable before the agent exists.

## Decision

- **MCP server on the official Python SDK (v2, `MCPServer`)**, stdio by default so Claude
  Desktop or an IDE can launch it, streamable HTTP as an option. Five tools:
  `query_metrics`, `search_logs`, `list_recent_deploys`, `get_pod_status`,
  `search_runbooks`. Kubernetes `get_events` stays in the stretch.
- **One read-only `Backend` protocol, two implementations.** The simulator reads a scenario
  file (fixed clock, metric points, logs, deploys, pods, and a hidden answer key) and is
  what Bench scores. The live backend reads Prometheus and the demo service's `/admin`
  endpoints. Both return the same Pydantic types, so the agent can't tell them apart.
- **A fixed metric vocabulary instead of PromQL.** Four named metrics map to PromQL inside
  the live backend. This is less flexible than letting the agent write queries, but it
  removes query injection, keeps the simulator small, and is easy to grade.
- **Guardrails in code.** No write methods exist on the backend; a test pins the tool list
  to an allowlist; tools carry read-only annotations; log results are labeled untrusted.
- **`search_runbooks` returns ranked sections, not an answer.** BM25 by default (no weights,
  works in CI and on the Mac), hybrid + rerank when Copilot's index and models are present.
  The agent writes the cited answer through `ModelClient`, so no second model call hides
  inside a tool.
- **Demo service as its own package (`packages/demo`).** A FastAPI checkout API that
  generates its own traffic, exposes Prometheus metrics, and takes three faults (latency,
  pool exhaustion, bad config recorded as a deploy). Its `/admin` endpoints stand in for a
  log store, a deploy history and the pod API. Keeping it out of `triage` keeps the
  system under test separate from the tool that inspects it.
- **Short alert timings for the demo** (5 s scrape and evaluation, `for: 30s`), so an alert
  arrives in under a minute. Production rules would wait longer.
- **Alert → Incident by label mapping until Sift exists.** A stand-in, not a parser.
- **Webhook image without Copilot.** `pagerless-copilot` is an optional extra of Triage;
  the webhook image drops from 901 MB to 288 MB.

## Consequences

- Bench can score the agent on scenarios with no Docker and no flakiness; the live demo
  shows the same tools work on a real alert.
- The demo's `/admin` API is not a real log store or Kubernetes. The Kubernetes stretch
  replaces pod status and logs with read-only kubectl calls behind the same tools.
- Adding a metric means adding a name, a PromQL mapping, and scenario data. That friction
  is intended.

## Alternatives considered

- **Raw PromQL tool**: more realistic, but opens query injection and makes the simulator a
  PromQL engine. Rejected.
- **Loki for logs, a real Postgres for the pool**: more realistic, but two more containers
  and more RAM on 8 GB for little demo value. Rejected for now.
- **Copilot answer inside `search_runbooks`**: hides a model call inside a tool, doubles
  cost per step and needs a key. Rejected; the agent cites sections itself.
