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
- **Label quality:** the 133 Gemini-labelled test items were checked by hand (see Results
  for the error rate). Gemini labelling cost $1.30 for 618 items.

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

_Filled in after the GPU run._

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
uv run python -m pagerless_sift table runs/sift/*.json
```
