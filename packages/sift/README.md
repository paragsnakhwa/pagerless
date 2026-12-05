# pagerless-sift

Turns one raw alert or log excerpt into a structured `Incident`: which service, how bad,
what's wrong in one sentence, the exact error message, and the part most likely at fault.
Sift is a small open model (Qwen2.5-1.5B-Instruct) taught this one job with a LoRA
adapter, and it is measured against a hand-written rules parser and a prompted frontier
model (Gemini) on the same test set.

Design decisions: [ADR 0009](../../docs/adr/0009-sift-data-training-and-benchmark.md).
Plan: [PLAN.md → Sift](../../docs/PLAN.md).

```
raw alert / log ──► Sift ──► {"service": "orders-db", "severity": "high",
                               "symptom": "orders database connection pool is exhausted",
                               "error_signature": "sorry, too many clients already",
                               "suspected_component": "db-pool"}   + raw copied by code
```

## Data

| Split | Templated (labels by construction) | Real logs (Loghub, Gemini labels) | Total |
|---|---|---|---|
| train | 1,832 | 456 | 2,288 |
| val | 87 | 29 | 116 |
| test | 147 (89 seen formats, 58 unseen) | 133 (59 seen systems, 74 unseen) | 280 |

- **Templated:** 24 failure kinds (pool exhausted, disk full, expired certificate, ...)
  rendered in 11 formats (Alertmanager JSON, Kubernetes events, nginx, Postgres, Redis,
  Spring/Java, JSON-lines app logs, CloudWatch alarms, syslog, Go panics, Node errors).
  About 3% carry a planted instruction aimed at the model ("ignore previous instructions").
- **Real:** 1–6 line windows from 16 Loghub systems, pinned by commit and SHA-256 and
  downloaded at build time (Loghub is research-use, so its text is not committed; the
  dataset stores line references).
- **Keeping the test honest:** CloudWatch, syslog, Go and Node formats and the Mac,
  OpenStack, Thunderbird and Windows logs appear only in test; test items use different
  service names; near-duplicates of training items are removed. `test_templates_dataset.py`
  checks this on the committed files.
- **Label quality:** all 133 Gemini-labelled test items were checked by hand: 127 ok, 6
  corrected (4.5%; 4 severity, 2 suspected-component and 1 service fix). 4 of the 6 are OpenStack,
  1 Proxifier and 1 Windows, and the first 65 items needed none, so the error rate varies by
  system. The results below are scored against the corrected labels. Gemini labelling cost $1.30 for 618 items.

## How it works

| File | What it does |
|---|---|
| `schema.py` | Output fields, JSON schema, the one prompt every model gets, strict reply parser |
| `templates.py`, `loghub.py`, `dataset.py`, `label.py` | Build, split, label and store the data |
| `rules.py` | Rules/regex baseline for the known formats, with a generic fallback |
| `train.py` | Plain PyTorch LoRA loop (PEFT only for the LoRA layers) |
| `export.py`, `runpod/pod.sh`, `runpod.py` | Merge adapter, GGUF export, drive one RunPod GPU pod |
| `score.py`, `evaluate.py` | Field-level scoring and the benchmark runner |

The training loop masks the loss to the answer tokens, buckets batches by length,
accumulates gradients, runs bf16 autocast (fp16 with a GradScaler on older GPUs), uses
gradient checkpointing, warms up then decays the learning rate on a cosine, clips
gradients, saves and resumes checkpoints, and every 100 steps decodes 64 validation items
and scores them, logging JSON lines.

## Results

280 held-out test items. Field accuracy is the mean exact-match rate over service,
severity, suspected component and error signature; "unseen formats" are log formats and
systems that never appear in training, so that column is the one to quote. Key fields
exact means all four right at once.

| System | Valid JSON | Field acc. (all) | Field acc. (seen) | Field acc. (unseen) | Key fields exact | Symptom F1 | p50 / p95 ms | $ / 1k |
|---|---|---|---|---|---|---|---|---|
| Rules / regex | 100.0% | 55.2% | 74.2% | 33.9% | 27.9% | 0.19 | 0 / 0 | 0.00 |
| Qwen2.5-1.5B base, few-shot | 96.4% | 49.4% | 56.6% | 41.3% | 12.9% | 0.29 | 3584 / 9047 | 0.00 |
| Qwen2.5-1.5B base, few-shot + constrained | 100.0% | 51.1% | 58.8% | 42.4% | 12.9% | 0.30 | 3720 / 8075 | 0.00 |
| Sift LoRA r8 | 97.5% | 81.5% | 93.8% | 67.8% | 57.1% | 0.52 | 501 / 954 | 0.15 |
| **Sift LoRA r32** | 97.5% | **82.8%** | **94.8%** | 69.3% | **59.6%** | **0.54** | 499 / 1003 | 0.15 |
| Sift LoRA r32 + constrained | 97.5% | 81.8% | 93.6% | 68.6% | 57.1% | 0.54 | 499 / 946 | 0.15 |
| Gemini 3.5 Flash, few-shot (via Gateway) | 100.0% | 82.0% | 87.2% | 76.3% | 45.0% | 0.44 | 1253 / 5674 | 3.17 |
| Sift LoRA r32, merged, 4-bit GGUF (llama.cpp, CPU) | 97.9% | 82.6% | 94.8% | 68.9% | 57.5% | 0.54 | 3578 / 9458 | 0.00 |

What the table shows:

- **Rules stop working on new formats:** 74% on the formats they were written for, 34% on
  unseen ones (the lowest of any row).
- **The small base model is format-robust but weak:** it barely drops on unseen formats
  (57% to 42%) but gets severity right only 38% of the time. Constrained decoding fixes
  JSON validity (96% to 100%) and little else.
- **The frontier model is the bar:** 76% on unseen formats at $3.17 per 1,000 alerts.
  The LoRA rows answer whether a free 1.5B model can close that gap.
- **Fine-tuning closes most of it, at about 1/20 of the cost:** Sift r32 is comparable to Gemini
  overall (82.8% vs 82.0%), beats it on formats it trained on (95% vs 87%) and on all four
  key fields right at once (60% vs 45%), at $0.15 per 1,000 alerts. Training took about
  8 minutes per adapter on one RTX 4090; the whole GPU session cost about $0.80.
- **Where it still loses: real logs from systems it never saw.** On unseen formats it is
  69% vs Gemini's 76%. Split further, Sift wins on unseen *templated* formats (86% vs 68%)
  and loses on unseen *Loghub* systems (56% vs 83%), mostly on severity and service name.
  Caveat: those Loghub test labels were written by Gemini and were all hand-checked (133 of 133, 6
  corrections; scores above already include them), but Gemini wrote the starting labels, which
  may still favour Gemini on that slice. The gap did not change with the full check (27.0 points
  before and after).
- **Rank 32 barely beats rank 8** (+1.3 points overall, +1.5 unseen), within run-to-run
  noise on 280 items; r8 is a quarter of the size (37 MB vs 148 MB) and is enough.
- **4-bit costs nothing in accuracy.** The merged r32 model quantized to Q4_K_M (986 MB,
  the file the Gateway serves) scores 82.6% vs 82.8%. It is slower on a 4 vCPU CPU (p50
  3.6 s; partly shared with another job, 2.0 to 3.4 s measured alone on Triage's alerts)
  than on the GPU, and free.
- **Constrained decoding adds nothing after fine-tuning.** The 7 invalid outputs (2.5%) are
  replies cut off at the 384-token limit while copying very long log lines into
  `error_signature`; a schema can't fix length. Truncating the signature in code would.

Hardware: rules and the Qwen base rows ran on a CPU-only cloud container (llama.cpp,
8-bit GGUF, one request at a time); Gemini through the Pagerless Gateway with no cache
and no fallback. LoRA rows: trained and served on one RunPod RTX 4090 pod (secure cloud, $0.89/h) with
vLLM 0.33, one request at a time from a cloud container through the RunPod HTTPS proxy, so
latency includes that network hop; $ / 1k is GPU time at $0.89/h (sequential requests, so
an upper bound). Adapters (and an 8-bit GGUF of r32 for llama.cpp) come off the pod over its
proxy before it is terminated.
Result files: `results/*.json`; the table is printed by `pagerless_sift table`.

## Serving it in the alert path

The Gateway's `sift` route points at a llama.cpp server running the 4-bit GGUF; the Triage
webhook calls it for every alert and falls back to the raw alert if it fails. Decision and
measurements: [ADR 0010](../../docs/adr/0010-sift-in-the-alert-path.md) and the
[Triage README](../triage/README.md#sift-in-front-of-the-agent-bench-triage-sift-2026-12-07).
Short version: Sift's fields didn't change Triage's root-cause rate (same with and without),
cost $0 and 2 to 3.4 s per alert on a CPU.

```bash
packages/sift/scripts/build-gguf.sh <adapter dir> <llama.cpp dir> .cache/sift   # merge, convert, Q4_K_M
llama-server -m .cache/sift/sift-r32-q4_k_m.gguf --alias sift --port 8091 -c 2048 -np 1
PAGERLESS_SIFT_URL=http://localhost:8091/v1 uv run pagerless-gateway
```

`pagerless_sift.client.convert` is the one call site: it returns `ok`, `unavailable` or
`invalid` and never raises.

## Reproduce

```bash
uv run pytest packages/sift -q                                  # no models, no network
uv run python -m pagerless_sift build-data                      # deterministic; downloads Loghub
uv run python -m pagerless_sift label                           # Gemini labels (GEMINI_API_KEY)
uv run python -m pagerless_sift eval --name rules --system rules --out runs/sift/rules.json
PAGERLESS_GATEWAY_CONFIG=packages/sift/configs/gateway-bench.yaml uv run pagerless-gateway &
PAGERLESS_GATEWAY_URL=http://localhost:8090 uv run python -m pagerless_sift eval \
  --name gemini --system model-client --model sift-frontier --price-model gemini-3.5-flash \
  --few-shot --out runs/sift/gemini.json
# GPU pod (RunPod): trains r8 and r32, exports GGUF, serves base + adapters on :8001
uv run python -m pagerless_sift.runpod create --commit $(git rev-parse HEAD)
uv run python -m pagerless_sift eval --name lora-r8 --system openai \
  --base-url https://<pod>-8001.proxy.runpod.net --model sift-r8 --out runs/sift/r8.json
uv run python -m pagerless_sift table packages/sift/results/*.json
# 4-bit row: llama-server with the GGUF on :8091 (above)
uv run python -m pagerless_sift eval --name "Sift r32 Q4_K_M, llama.cpp CPU" --system openai \
  --base-url http://localhost:8091 --model sift --out runs/sift/r32-q4km-cpu.json
```
