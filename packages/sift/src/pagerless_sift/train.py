"""LoRA fine-tune with a plain PyTorch training loop.

PEFT supplies only the LoRA layers; everything a trainer would hide is written out here:
loss masking to the answer tokens, length-bucketed batches with padding, gradient
accumulation, mixed precision (bf16 autocast, or fp16 with a GradScaler on GPUs without
bf16), gradient checkpointing, warmup + cosine learning rate, gradient clipping,
checkpoint save and resume, and an eval hook that decodes held-out items and scores them.

Run on a GPU machine (``pip install -e packages/core -e 'packages/sift[train]'``):

    python -m pagerless_sift.train --base Qwen/Qwen2.5-1.5B-Instruct --rank 8 --out runs/r8
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch
from peft import LoraConfig, PeftModel, get_peft_model
from torch import nn
from transformers import AutoModelForCausalLM, AutoTokenizer, PreTrainedTokenizerBase

from pagerless_sift import dataset
from pagerless_sift.schema import SYSTEM_PROMPT, parse_reply, target_json, user_prompt
from pagerless_sift.score import aggregate, score_item

IGNORE = -100
LORA_TARGETS = ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]


@dataclass
class Config:
    base: str = "Qwen/Qwen2.5-1.5B-Instruct"
    out: str = "runs/sift"
    rank: int = 8
    alpha: int = 0
    """0 means 2 x rank."""
    dropout: float = 0.05
    lr: float = 2e-4
    epochs: float = 2.0
    batch_size: int = 8
    grad_accum: int = 2
    warmup_frac: float = 0.03
    max_len: int = 1536
    precision: str = "bf16"
    """bf16, fp16 or fp32."""
    grad_checkpointing: bool = True
    eval_every: int = 100
    eval_items: int = 64
    save_every: int = 200
    seed: int = 0
    resume: bool = False
    limit_train: int = 0
    """Use only this many training items (0 = all); for smoke tests."""


# ---- data ----


def messages_for(raw: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt(raw)},
    ]


@dataclass(frozen=True)
class Example:
    input_ids: list[int]
    labels: list[int]


def encode(item: dataset.Item, tok: PreTrainedTokenizerBase, max_len: int) -> Example | None:
    """Prompt tokens + answer tokens; only the answer (and end token) carries loss."""
    assert item.raw is not None and item.label is not None
    prompt = tok.apply_chat_template(
        messages_for(item.raw), add_generation_prompt=True, tokenize=False
    )
    prompt_ids = tok(prompt, add_special_tokens=False)["input_ids"]
    answer_ids = tok(target_json(item.label) + tok.eos_token, add_special_tokens=False)["input_ids"]
    ids = prompt_ids + answer_ids
    if len(ids) > max_len:
        return None
    return Example(ids, [IGNORE] * len(prompt_ids) + answer_ids)


def batches(
    examples: Sequence[Example], batch_size: int, rng: random.Random
) -> list[list[Example]]:
    """Length-bucketed batches in random order: similar lengths pad less."""
    order = sorted(range(len(examples)), key=lambda i: len(examples[i].input_ids))
    chunks = [
        [examples[i] for i in order[k : k + batch_size]] for k in range(0, len(order), batch_size)
    ]
    rng.shuffle(chunks)
    return chunks


def collate(batch: Sequence[Example], pad_id: int) -> dict[str, torch.Tensor]:
    width = max(len(e.input_ids) for e in batch)
    ids = torch.full((len(batch), width), pad_id, dtype=torch.long)
    labels = torch.full((len(batch), width), IGNORE, dtype=torch.long)
    mask = torch.zeros((len(batch), width), dtype=torch.long)
    for row, e in enumerate(batch):
        n = len(e.input_ids)
        ids[row, :n] = torch.tensor(e.input_ids)
        labels[row, :n] = torch.tensor(e.labels)
        mask[row, :n] = 1
    return {"input_ids": ids, "labels": labels, "attention_mask": mask}


# ---- schedule ----


def lr_at(step: int, total: int, warmup: int, peak: float) -> float:
    """Linear warmup to ``peak``, then cosine decay to 10% of it."""
    if step < warmup:
        return peak * (step + 1) / warmup
    progress = (step - warmup) / max(1, total - warmup)
    return peak * (0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * min(1.0, progress))))


# ---- model ----


def autocast_dtype(precision: str) -> torch.dtype | None:
    return {"bf16": torch.bfloat16, "fp16": torch.float16}.get(precision)


def load_model(cfg: Config, device: torch.device) -> tuple[nn.Module, PreTrainedTokenizerBase]:
    tok = AutoTokenizer.from_pretrained(cfg.base)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    # Frozen base weights stay in the low-precision dtype to save memory; the LoRA weights
    # are trained in fp32 and the forward pass runs under autocast.
    base_dtype = autocast_dtype(cfg.precision) or torch.float32
    base = AutoModelForCausalLM.from_pretrained(cfg.base, dtype=base_dtype, device_map=str(device))
    if cfg.grad_checkpointing:
        base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        base.enable_input_require_grads()
    lora = LoraConfig(
        r=cfg.rank,
        lora_alpha=cfg.alpha or 2 * cfg.rank,
        lora_dropout=cfg.dropout,
        target_modules=LORA_TARGETS,
        task_type="CAUSAL_LM",
    )
    model: nn.Module = get_peft_model(base, lora)
    for p in model.parameters():
        if p.requires_grad:
            p.data = p.data.float()
    return model, tok


def trainable_params(model: nn.Module) -> tuple[int, int]:
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    total = sum(p.numel() for p in model.parameters())
    return trainable, total


# ---- eval hook ----


@torch.no_grad()
def generate(
    model: nn.Module,
    tok: PreTrainedTokenizerBase,
    raws: Sequence[str],
    device: torch.device,
    precision: str,
    max_new_tokens: int = 256,
    batch_size: int = 16,
) -> list[str]:
    """Greedy decoding, left-padded batches."""
    model.eval()
    tok.padding_side = "left"
    out: list[str] = []
    for k in range(0, len(raws), batch_size):
        prompts = [
            tok.apply_chat_template(messages_for(r), add_generation_prompt=True, tokenize=False)
            for r in raws[k : k + batch_size]
        ]
        enc = tok(prompts, return_tensors="pt", padding=True, add_special_tokens=False).to(device)
        with torch.autocast(
            device.type,
            dtype=autocast_dtype(precision) or torch.float32,
            enabled=autocast_dtype(precision) is not None,
        ):
            gen = model.generate(  # type: ignore[operator]
                **enc, max_new_tokens=max_new_tokens, do_sample=False, pad_token_id=tok.pad_token_id
            )
        for row in gen[:, enc["input_ids"].shape[1] :]:
            out.append(str(tok.decode(row, skip_special_tokens=True)))
    tok.padding_side = "right"
    model.train()
    return out


@torch.no_grad()
def eval_loss(
    model: nn.Module, examples: Sequence[Example], pad_id: int, device: torch.device, cfg: Config
) -> float:
    model.eval()
    total, count = 0.0, 0
    for k in range(0, len(examples), cfg.batch_size):
        batch = {
            key: v.to(device)
            for key, v in collate(examples[k : k + cfg.batch_size], pad_id).items()
        }
        with torch.autocast(
            device.type,
            dtype=autocast_dtype(cfg.precision) or torch.float32,
            enabled=autocast_dtype(cfg.precision) is not None,
        ):
            loss = model(**batch).loss
        n = int((batch["labels"] != IGNORE).sum())
        total += float(loss) * n
        count += n
    model.train()
    return total / max(1, count)


def eval_decode(
    model: nn.Module,
    tok: PreTrainedTokenizerBase,
    items: Sequence[dataset.Item],
    device: torch.device,
    precision: str,
) -> dict[str, float | int]:
    replies = generate(model, tok, [i.raw or "" for i in items], device, precision)
    scores = [
        score_item(parse_reply(r), i.label) for r, i in zip(replies, items, strict=True) if i.label
    ]
    return aggregate(scores).as_dict()


# ---- checkpoints ----


def save_checkpoint(
    path: Path,
    model: nn.Module,
    opt: torch.optim.Optimizer,
    scaler: torch.amp.GradScaler | None,
    state: dict[str, Any],
) -> None:
    path.mkdir(parents=True, exist_ok=True)
    assert isinstance(model, PeftModel)
    model.save_pretrained(str(path / "adapter"))
    torch.save(
        {
            "optimizer": opt.state_dict(),
            "scaler": scaler.state_dict() if scaler else None,
            "state": state,
            "torch_rng": torch.get_rng_state(),
            "cuda_rng": torch.cuda.get_rng_state_all() if torch.cuda.is_available() else None,
        },
        path / "trainer.pt",
    )


def load_checkpoint(
    path: Path,
    model: nn.Module,
    opt: torch.optim.Optimizer,
    scaler: torch.amp.GradScaler | None,
) -> dict[str, Any]:
    from peft import set_peft_model_state_dict
    from safetensors.torch import load_file

    weights = load_file(str(path / "adapter" / "adapter_model.safetensors"))
    set_peft_model_state_dict(model, weights)
    blob = torch.load(path / "trainer.pt", weights_only=False)
    opt.load_state_dict(blob["optimizer"])
    if scaler and blob["scaler"]:
        scaler.load_state_dict(blob["scaler"])
    torch.set_rng_state(blob["torch_rng"])
    if blob["cuda_rng"] is not None and torch.cuda.is_available():
        torch.cuda.set_rng_state_all(blob["cuda_rng"])
    state: dict[str, Any] = blob["state"]
    return state


# ---- loop ----


def _log(fh: Any, record: dict[str, Any]) -> None:
    line = json.dumps(record)
    print(line, flush=True)
    fh.write(line + "\n")
    fh.flush()


def train(
    cfg: Config,
    train_items: Sequence[dataset.Item] | None = None,
    val_items: Sequence[dataset.Item] | None = None,
) -> dict[str, Any]:
    random.seed(cfg.seed)
    torch.manual_seed(cfg.seed)
    out = Path(cfg.out)
    out.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if cfg.precision == "bf16" and device.type == "cuda" and not torch.cuda.is_bf16_supported():
        cfg.precision = "fp16"  # e.g. a T4

    train_items = list(train_items or dataset.load_items("train"))
    val_items = list(val_items or dataset.load_items("val"))
    train_items = [i for i in train_items if i.label is not None]
    val_items = [i for i in val_items if i.label is not None]
    if cfg.limit_train:
        train_items = random.Random(cfg.seed).sample(
            train_items, min(cfg.limit_train, len(train_items))
        )

    model, tok = load_model(cfg, device)
    encoded = [encode(i, tok, cfg.max_len) for i in train_items]
    examples = [e for e in encoded if e is not None]
    val_examples = [e for e in (encode(i, tok, cfg.max_len) for i in val_items) if e is not None]
    eval_subset = random.Random(cfg.seed).sample(val_items, min(cfg.eval_items, len(val_items)))

    steps_per_epoch = math.ceil(len(examples) / cfg.batch_size / cfg.grad_accum)
    total_steps = max(1, int(steps_per_epoch * cfg.epochs))
    warmup = max(1, int(total_steps * cfg.warmup_frac))
    params = [p for p in model.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=cfg.lr, weight_decay=0.0)
    scaler = torch.amp.GradScaler(device.type) if cfg.precision == "fp16" else None
    amp_dtype = autocast_dtype(cfg.precision)

    state: dict[str, Any] = {"step": 0, "epoch": 0, "batch_in_epoch": 0, "tokens": 0}
    ckpt = out / "checkpoint"
    if cfg.resume and (ckpt / "trainer.pt").exists():
        state = load_checkpoint(ckpt, model, opt, scaler)

    log = (out / "train_log.jsonl").open("a")
    trainable, total = trainable_params(model)
    _log(
        log,
        {
            "event": "start",
            "config": asdict(cfg),
            "train_examples": len(examples),
            "dropped_too_long": len(encoded) - len(examples),
            "val_examples": len(val_examples),
            "total_steps": total_steps,
            "trainable_params": trainable,
            "total_params": total,
            "device": str(device),
            "resumed_at": state["step"],
        },
    )

    model.train()
    t0 = time.perf_counter()
    running = 0.0

    def micro_batches() -> Iterator[tuple[int, int, list[Example]]]:
        epoch = state["epoch"]
        while True:
            order = batches(examples, cfg.batch_size, random.Random(cfg.seed + epoch))
            start = state["batch_in_epoch"] if epoch == state["epoch"] else 0
            for b in range(start, len(order)):
                yield epoch, b, order[b]
            epoch += 1

    stream = micro_batches()
    while state["step"] < total_steps:
        for g in opt.param_groups:
            g["lr"] = lr_at(state["step"], total_steps, warmup, cfg.lr)
        step_loss = 0.0
        for _ in range(cfg.grad_accum):
            epoch, b, batch = next(stream)
            tensors = {k: v.to(device) for k, v in collate(batch, tok.pad_token_id).items()}
            with torch.autocast(
                device.type, dtype=amp_dtype or torch.float32, enabled=amp_dtype is not None
            ):
                loss = model(**tensors).loss / cfg.grad_accum
            (scaler.scale(loss) if scaler else loss).backward()
            step_loss += loss.item()
            state["tokens"] += int(tensors["attention_mask"].sum())
            state["epoch"], state["batch_in_epoch"] = epoch, b + 1
        if scaler:
            scaler.unscale_(opt)
        grad_norm = float(torch.nn.utils.clip_grad_norm_(params, 1.0))
        if scaler:
            scaler.step(opt)
            scaler.update()
        else:
            opt.step()
        opt.zero_grad(set_to_none=True)
        state["step"] += 1
        running = step_loss if running == 0.0 else 0.9 * running + 0.1 * step_loss

        if state["step"] % 10 == 0 or state["step"] == total_steps:
            elapsed = time.perf_counter() - t0
            _log(
                log,
                {
                    "event": "step",
                    "step": state["step"],
                    "loss": round(step_loss, 4),
                    "loss_ema": round(running, 4),
                    "lr": opt.param_groups[0]["lr"],
                    "grad_norm": round(grad_norm, 3),
                    "epoch": state["epoch"],
                    "tokens": state["tokens"],
                    "elapsed_s": round(elapsed, 1),
                    "gpu_mem_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2)
                    if device.type == "cuda"
                    else None,
                },
            )
        if state["step"] % cfg.eval_every == 0 or state["step"] == total_steps:
            val_loss = eval_loss(model, val_examples, tok.pad_token_id, device, cfg)
            record = {
                "event": "eval",
                "step": state["step"],
                "val_loss": round(val_loss, 4),
                **eval_decode(model, tok, eval_subset, device, cfg.precision),
            }
            _log(log, record)
        if state["step"] % cfg.save_every == 0 or state["step"] == total_steps:
            save_checkpoint(ckpt, model, opt, scaler, state)

    assert isinstance(model, PeftModel)
    model.save_pretrained(str(out / "adapter"))
    tok.save_pretrained(str(out / "adapter"))
    summary = {
        "event": "done",
        "steps": state["step"],
        "tokens": state["tokens"],
        "train_seconds": round(time.perf_counter() - t0, 1),
    }
    _log(log, summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pagerless_sift.train")
    defaults = Config()
    for name, value in asdict(defaults).items():
        flag = "--" + name.replace("_", "-")
        if isinstance(value, bool):
            p.add_argument(flag, action=argparse.BooleanOptionalAction, default=value)
        else:
            p.add_argument(flag, type=type(value), default=value)
    cfg = Config(**vars(p.parse_args(argv)))
    train(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
