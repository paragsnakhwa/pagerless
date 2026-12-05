# ADR 0009: Sift data, training loop and benchmark

Status: accepted, 2026-12-01

## Context

Sift turns one raw alert or log excerpt into the `Incident` fields Triage needs. PLAN.md
fixes the shape: a 0.5B–1.5B open model with a LoRA adapter, trained with a plain PyTorch
loop on a rented GPU, served on an 8 GB Mac, and compared with rules, constrained decoding
and a frontier model. The open questions were where the labels come from, how to keep the
test set honest, and how to score free-form fields.

## Decision

- **Output = `Incident` minus `raw`.** The model writes five fields (`SiftFields`); code
  copies `raw` from the input, so the model never echoes a long log and can't alter it.
  `suspected_component` uses a closed 16-word vocabulary so it can be scored exactly.
- **Two data sources.** Templated alerts and logs (24 failure kinds × 11 formats) are
  labelled by construction: the generator writes the log, so it knows the answer and no
  labeller is needed. Real logs come from Loghub (16 systems, pinned commit and SHA-256),
  labelled by `gemini-3.5-flash` with the same instructions every model gets.
- **Leakage guards.** Four formats (CloudWatch, syslog, Go panic, Node errors) and four
  Loghub systems (Mac, OpenStack, Thunderbird, Windows) appear only in the test split;
  test items use a separate pool of service names; Loghub train windows come from the first
  70% of each file and test windows from the last 30%; any val/test item whose
  number-masked text matches a train item is dropped. Tests check all of this on the
  committed files.
- **Human check of teacher labels.** All 133 Gemini-labelled test items are reviewed by hand
  on a local review page; checked items become `label_by: human` and the fix rate is reported as the
  label error rate.
- **Loghub text is not committed.** Its terms are research/academic use with citation, so
  the dataset stores `(system, start, end)` references and rebuilds the text from the
  pinned download.
- **Base model Qwen2.5-1.5B-Instruct** (Apache 2.0, good llama.cpp support, fits 8 GB as an
  8-bit GGUF). LoRA on all attention and MLP projections, rank 8 and 32.
- **Training loop in plain PyTorch** (`train.py`): loss only on answer tokens,
  length-bucketed batches, gradient accumulation, bf16 autocast (fp16 + GradScaler on GPUs
  without bf16), gradient checkpointing, warmup + cosine LR, clipping, checkpoint and
  resume, and an eval hook that decodes 64 validation items and scores them.
- **One runner for every row** (`evaluate.py`): rules in process; local models through any
  OpenAI-compatible server (vLLM on the GPU, llama.cpp on the Mac), with JSON-schema
  constrained decoding as a flag; Gemini through the Gateway with a bench config that has
  no fallback and no semantic cache, so one row is one model and no answer is reused.
- **Scoring.** Exact match after normalisation for service, severity, component and error
  signature; field accuracy is their mean (the headline); token F1 for the free-text
  symptom; results split by seen vs unseen formats.
- **GPU: RunPod, pay as you go**, one pod that trains both ranks, exports
  GGUF files and then serves base + adapters with vLLM for the benchmark.

## Consequences

- Templated items make known-format scores optimistic for every system, the rules parser
  most of all (it was written for the same formats). The unseen-format split is the number
  to quote.
- The teacher and the frontier row are both Gemini; on Loghub items Gemini would
  grade close to itself. The human check (all 133 test items, 6 corrected) limits this.
- The symptom field is scored loosely (token F1); a judge would be fairer but costs more.
