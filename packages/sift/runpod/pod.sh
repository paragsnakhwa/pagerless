#!/usr/bin/env bash
# Runs inside the RunPod container (runpod/pytorch on Ubuntu 24.04: CUDA, Python 3.12);
# installs vLLM, which brings its own torch and transformers. Trains both LoRA adapters, then serves base + adapters with vLLM.
#
#   :8000  read-only file server over /workspace/out (logs, adapters) for the driver to fetch
#   :8001  vLLM OpenAI-compatible API: models "base", "sift-r8", "sift-r32"
#
# Env: SIFT_COMMIT (git sha to check out), SIFT_RANKS (default "8 32"), SIFT_EPOCHS.
set -euo pipefail
OUT=/workspace/out
mkdir -p "$OUT"
exec > >(tee -a "$OUT/pod.log") 2>&1
echo "pod start $(date -u +%FT%TZ) commit=${SIFT_COMMIT}"
nvidia-smi --query-gpu=name,memory.total --format=csv | tee "$OUT/gpu.txt"

(cd "$OUT" && python3 -m http.server 8000 >/dev/null 2>&1 &)

cd /workspace
if [ ! -d pagerless ]; then
  git clone --filter=blob:none https://github.com/paragsnakhwa/pagerless.git
fi
cd pagerless
git fetch origin "${SIFT_COMMIT}" && git checkout --detach "${SIFT_COMMIT}"
python3 -m venv /workspace/venv && . /workspace/venv/bin/activate
pip install --quiet "vllm==0.33.0" "peft>=0.13" -e packages/core -e packages/sift

for r in ${SIFT_RANKS:-8 32}; do
  if [ ! -f "$OUT/r$r/adapter/adapter_model.safetensors" ]; then
    echo "train r$r $(date -u +%FT%TZ)"
    python3 -m pagerless_sift.train --rank "$r" --epochs "${SIFT_EPOCHS:-2}" --out "$OUT/r$r" --resume
  fi
done
echo "training done $(date -u +%FT%TZ)" | tee "$OUT/TRAINING_DONE"

# GGUF (8-bit) of each merged model, for llama.cpp on the Mac. The converter is pure Python.
if [ ! -d /workspace/llama.cpp ]; then
  git clone --depth 1 --branch v1.1.0 https://github.com/ggml-org/llama.cpp /workspace/llama.cpp
  pip install --quiet /workspace/llama.cpp/gguf-py sentencepiece || true  # not its requirements file: that pins a CPU torch
fi
for r in ${SIFT_RANKS:-8 32}; do
  if [ ! -f "$OUT/r$r/sift-r$r-q8_0.gguf" ]; then
    python3 -m pagerless_sift.export --adapter "$OUT/r$r/adapter" --out /workspace/merged-r$r || continue
    python3 /workspace/llama.cpp/convert_hf_to_gguf.py /workspace/merged-r$r --outtype q8_0 \
      --outfile "$OUT/r$r/sift-r$r-q8_0.gguf" || echo "gguf export failed for r$r"
  fi
done
echo "export done $(date -u +%FT%TZ)" | tee "$OUT/EXPORT_DONE"

LORAS=""
for r in ${SIFT_RANKS:-8 32}; do LORAS="$LORAS sift-r$r=$OUT/r$r/adapter"; done
exec vllm serve Qwen/Qwen2.5-1.5B-Instruct --port 8001 --served-model-name base \
  --enable-lora --max-lora-rank 32 --max-loras 2 --lora-modules $LORAS \
  --max-model-len 4096 --gpu-memory-utilization 0.85
