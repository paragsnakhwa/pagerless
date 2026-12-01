# ADR 0006: Provider routing, and Gemini for the first judged runs

Status: accepted, 2026-11-30

## Context

Answer quality, the LLM judge and the Triage agent all need a model API. Initially only a
Gemini API key (free tier) was available, without an Anthropic key. The architecture rule is
that services ask for logical model names (`copilot-answer`, `judge`, `triage-planner`)
and swapping models is config, not code. Until now only `AnthropicModelClient` existed.

## Decision

- **`RoutedModelClient` in `core`.** A route table maps logical names to concrete model
  ids; the id's prefix picks the provider (`claude-*` → Anthropic, `gemini-*` → Google).
  `PAGERLESS_MODEL_<NAME>` overrides one route, `PAGERLESS_PROVIDER` picks a default table,
  and otherwise whichever key is set decides. This is the Gateway's route table in
  process; when the Gateway lands, the table moves there and services don't change.
- **`GeminiModelClient` on plain httpx** against the REST `generateContent` endpoint, not
  the Google SDK: one endpoint, and retries and throttling stay explicit and unit-tested.
  It spaces requests (`PAGERLESS_GEMINI_RPM`, default 10), retries 429 and 5xx using the
  server's `RetryInfo` delay or jittered exponential backoff, and fails fast on a daily
  quota (`QuotaExhaustedError`). The key goes in a header, never the URL.
- **Different models for answering and judging.** Gemini defaults: `copilot-answer` →
  `gemini-3.1-flash-lite`, `judge` → `gemini-3.5-flash`. Both have a free tier;
  `gemini-3.1-pro-preview` has none, so a Pro judge isn't an option on this key. Both are
  Gemini models, so some same-family leniency is possible; the judge–human kappa on 25
  hand labels is the check, and a Claude judge can be swapped in with one env var.
  Measured 2026-12-01: kappa 0.10 on the 1-5 scale, the judge never more lenient than the
  human (6 lower, 0 higher); the labels were nearly all 5s, so this is weak evidence either
  way (Bench README, "Judge vs human agreement").
- **Cost at paid list prices** (ai.google.dev pricing page, 2026-11-30), even though free-tier
  calls cost $0, so $/query compares across providers. Thinking tokens count as output.

## Consequences

- Free-tier quotas were too small for the judge: `gemini-3.5-flash` (served as
  `gemini-3.6-flash`) allowed 20 requests a day, so the first judged run stopped after 17 of
  80 questions. Bench now appends each finished question to a checkpoint file and a rerun
  resumes from it; the run was finished on prepaid credit. Served model names can differ
  from the requested ones, so reports use the model id the API returned. The served judge
  has no listed price, so Bench reports judge tokens, not a judge $ metric.
- Free-tier prompts may be used by Google. Only the public corpus and golden set are sent.
- Reported numbers name the model that produced them; Gemini and Claude numbers are not
  mixed in one row.
