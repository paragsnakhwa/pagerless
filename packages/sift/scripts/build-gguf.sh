#!/usr/bin/env bash
# Build the 4-bit Sift GGUF that the Gateway's `sift` route serves through llama.cpp.
# Merge the LoRA adapter into Qwen2.5-1.5B-Instruct, convert to GGUF, quantize to Q4_K_M
# (about 1 GB; 82.6% field accuracy vs 82.8% for the unquantized adapter on 280 test items).
#
#   packages/sift/scripts/build-gguf.sh <adapter dir> <llama.cpp checkout, built> <out dir>
#
# Needs `uv sync --all-packages --extra train` (torch, transformers, peft) and llama.cpp built
# with its llama-quantize target. Merging loads the 1.5B model in bf16 (about 3.5 GB of RAM):
# on the 8 GB Mac, run it with nothing else heavy open. Downloads the base model from Hugging Face.
set -euo pipefail
ADAPTER=${1:?adapter dir}; LLAMA=${2:?llama.cpp dir}; OUT=${3:?out dir}
mkdir -p "$OUT"
uv run python -m pagerless_sift.export --adapter "$ADAPTER" --out "$OUT/merged"
# The converter needs gguf-py and sentencepiece, not llama.cpp's pinned requirements.
uv run --with "$LLAMA/gguf-py" --with sentencepiece \
  python "$LLAMA/convert_hf_to_gguf.py" "$OUT/merged" --outtype f16 --outfile "$OUT/sift-f16.gguf"
"$LLAMA/build/bin/llama-quantize" "$OUT/sift-f16.gguf" "$OUT/sift-r32-q4_k_m.gguf" Q4_K_M
rm -rf "$OUT/merged" "$OUT/sift-f16.gguf"
echo "built $OUT/sift-r32-q4_k_m.gguf"
