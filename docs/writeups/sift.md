# Sift: a $0.80 fine-tune that sifts noisy logs into JSON

**The problem.** Alerts and logs arrive in dozens of formats. Before an agent can reason
about an incident, something has to say which service, how bad, what the error is, and
which part is likely at fault, as strict JSON, cheaply, for every alert.

**What I built.** A LoRA fine-tune of Qwen2.5-1.5B-Instruct, a small open model. LoRA trains
a few small extra weight matrices instead of the whole model, so it fits one rented GPU for
minutes. I wrote the training loop in plain PyTorch (loss only on answer tokens, mixed
precision, gradient checkpointing, checkpoints, eval every 100 steps). Data: 2,288 training
examples from templated alerts in 11 formats plus real Loghub log windows labelled by Gemini.
Some formats and systems appear only in the test set, to measure how it handles the new.

**What the numbers say** (280 held-out test items):

| System | Field accuracy | New formats | All 4 key fields right | $ per 1,000 alerts |
|---|---|---|---|---|
| Regex rules | 55% | 34% | 28% | 0 |
| Qwen 1.5B, no fine-tune | 50% | 42% | 13% | 0 |
| **Sift (LoRA r32)** | **82.8%** | 69% | **60%** | **0.15** |
| Gemini 3.5 Flash | 82.0% | **76%** | 45% | 3.17 |

- Fine-tuning moved the small model from 50% to 83%, level with Gemini overall and better
  at getting every key field right at once, for about 1/20 of the cost.
- Rules work on the formats they were written for (74%) and collapse on new ones (34%).
- Rank 8 was nearly as good as rank 32 (81.5% vs 82.8%) at a quarter of the size.
- Training took about 8 minutes per adapter on one RTX 4090; the whole GPU session cost about $0.80.

**Honest limits.**
- On real logs from systems it never saw, Sift loses clearly: 56% vs Gemini's 83%, mostly
  on severity and service name.
- Those real-log test labels were written by Gemini, which may favour Gemini. I hand-checked
  all 133 and corrected 6 (4.5%; four of them in one system).
- Cost assumes the GPU is busy; requests were sent one at a time, so $0.15 is an upper
  bound for that setup. Sift is wired optionally into the Triage alert path via the Gateway's `sift` route (ADR 0010/0011), where it powers local alert grouping.

**What I'd do next.** More real-log variety in training (the gap is there, not in
templates), and truncating very long error strings in code, which caused all 7 invalid outputs.
