"""Merge a LoRA adapter into its base model and save a plain Hugging Face checkpoint.

The merged checkpoint is what llama.cpp's ``convert_hf_to_gguf.py`` turns into a GGUF file
for the Mac (see ``runpod/pod.sh``).

    python -m pagerless_sift.export --adapter runs/r8/adapter --out runs/r8/merged
"""

from __future__ import annotations

import argparse

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer


def merge(base: str, adapter: str, out: str) -> None:
    model = AutoModelForCausalLM.from_pretrained(base, dtype=torch.bfloat16)
    merged = PeftModel.from_pretrained(model, adapter).merge_and_unload()
    merged.save_pretrained(out)
    AutoTokenizer.from_pretrained(base).save_pretrained(out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pagerless_sift.export")
    p.add_argument("--base", default="Qwen/Qwen2.5-1.5B-Instruct")
    p.add_argument("--adapter", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    merge(args.base, args.adapter, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
