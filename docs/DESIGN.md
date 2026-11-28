# Pagerless design

The living system design and 4-week plan is a Claude Doc:
https://claude.ai/artifact/GjVQm63vwEhUW9bEKeZ4qT

Summary of what the code relies on:

- **Gateway is the spine.** Every model call goes through `pagerless_core.ModelClient`;
  once the Gateway exists, one implementation points at it and services request logical
  model names (`sift`, `triage-planner`, `copilot-answer`, `judge`).
- **Incident path.** Alert -> Sift (`Incident`) -> Triage (read-only MCP tools on a
  scenario simulator; `search_runbooks` calls Copilot) -> human approval (actions are
  simulated, never executed).
- **Bench scores everything** through the same interfaces, and gates PRs in CI.
- **Hardware.** M1 Mac with 8 GB: small models locally (bge-small, MiniLM cross-encoder,
  1.5B LLMs via llama.cpp/Ollama), LanceDB embedded, heavy jobs in the cloud, Sift
  training and the vLLM load test on a rented GPU.

Architecture decisions go in `docs/adr/NNNN-title.md`.
