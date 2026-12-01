# Human review: the two jobs Bench needs from you

Two short jobs, both done in a browser with a generated page. No coding.

**Why these exist.** Bench scores Copilot against a *golden set* (80 questions with the
right answer and the right source docs), and an *LLM judge* grades answers. Both were
written by a model, so a human has to check them once: otherwise a wrong question or a
lenient judge quietly corrupts every number.

## Generate the pages

Needs a judged run (`runs/copilot-answers.json`, made by `bench copilot-answers`).

```bash
uv run bench review-sheets --run runs/copilot-answers.json --out-dir review
open review/golden-review.html review/answer-labels.html    # macOS
```

The pages are single offline files. Your progress autosaves in the browser, so you can close
the tab and come back (same browser, same file path). Press **Export** to download your
answers as JSON.

## Job 1: review the 80 golden questions (about 2 hours)

File: `packages/bench/data/golden/v1.jsonl` (the data), `review/golden-review.html` (the page).

For each question, pick one:

- **Accept**: a real on-call engineer would ask this, the reference answer is right, and the
  listed source docs back it.
- **Fix**: good idea but something is off. Say what in the note (wrong detail in the answer,
  a missing source doc, a vague question).
- **Reject**: not a useful question, or wrong in a way that can't be patched.

Tips: open each source to check the reference answer against the text; use *Search corpus*
to find a missing source; for *unanswerable* items, search to confirm no doc answers them
(if one does, Reject). Quoted evidence is highlighted in yellow.

Hand back `golden-review-labels.json`. It then updates `v1.jsonl` (`reviewed: true`, fixes
applied, rejects dropped) and the baseline is regenerated.

## Job 2: label 25 answers (about 45 minutes)

Page: `review/answer-labels.html`. The 25 answers are a fixed random sample across question
types (including 4 unanswerable). The judge's scores are hidden from you on purpose.

For each answer give three things, using only the retrieved context shown (not what you know):

| Field | Meaning |
|---|---|
| Correctness 1-5 | 5 = same substance as the reference, nothing wrong; 3 = partly right or missing key steps; 1 = wrong. For unanswerable: 5 = clean "not in the docs", 1 = confident invention. |
| Faithful yes/no | Yes only if *every* claim is supported by the retrieved context. One unsupported claim = No. |
| Abstained yes/no | Did the assistant decline to answer? |

Hand back `answer-labels.json`.

## How it feeds the judge-agreement number

```bash
uv run bench judge-agreement --labels answer-labels.json --run runs/copilot-answers.json
```

- **Cohen's kappa** on faithful (yes/no): how often you and the judge agree, after removing
  the agreement you'd get by luck. Rough guide: above 0.8 strong, 0.6-0.8 good, below 0.4
  weak. The judge counts as "faithful" when it found every claim supported.
- **Spearman** on correctness: do you and the judge order the answers the same way (1 = yes,
  0 = unrelated).
- Also printed: exact-match and within-1-point rates, and the mean gap (positive = the judge
  is more generous than you).

Go in with the answers you'd defend; it is fine, and useful, if you disagree with the judge.
These numbers go in the README results table and the resume bullet.
