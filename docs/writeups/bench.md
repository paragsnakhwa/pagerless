# Bench: did quality get worse, and what did it cost?

**The problem.** Every change to an AI system can quietly make it worse. You need a number
on every pull request, and it must be cheap enough to actually run.

**What I built.** One evaluation harness for all five parts:
- An 80-question golden set with graded sources (primary, supporting, tangential), five
  question types including 12 the corpus can't answer, and provenance on every item. I
  reviewed all 80.
- Retrieval metrics (recall@5, MRR, nDCG@10) with bootstrap confidence intervals, so a
  "win" inside the noise is called noise.
- A claim-level LLM judge: it splits an answer into claims and checks each against the
  sources, plus a 1-5 correctness score and whether the answer refused.
- A CI gate: keyword retrieval on all 80 questions, compared with a committed baseline.

**What the numbers say.**

| Check | Result |
|---|---|
| CI gate time, model downloads | about 2 s, none |
| Deliberate regression (drop the title from each chunk) | recall@5 −5 points, **gate fails** |
| Run-to-run spread on retrieval | zero (fixed corpus and models) |
| Full judged run, 80 questions | about 160 model calls, about $0.56 of judge tokens |
| Judge vs my labels, 25 answers | within 1 point on 21, abstention agreed 24/25 |
| Judge leniency | stricter than me 6 times, more lenient 0 times |
| Second judge (Gemma 4 31B) vs first (Gemini Flash), 80 answers | within 1 point on 79, kappa 0.64 |

The gate tolerates one question losing its only relevant document (1/68 = 0.015) and fails
on two, because the spread is zero and that is the smallest real change.

**Honest limits.**
- Same-vendor judging: Gemini grades Gemini answers. The only API key is Gemini, so a judge
  from another company was not possible. I added a second judge from a different model
  family, Google's open Gemma 4, plus plain rules. The two judges agree closely (kappa 0.64),
  but Gemma found unsupported claims in 5 answers the first judge passed, and two of those
  are real misses I could see in the sources. So the first judge was a little generous on
  faithfulness, and both judges are still Google models.
- Kappa (agreement beyond chance) between the judge and me is only 0.10 on the 1-5 scale,
  because I gave 24 of 25 answers a 5. That is weak evidence either way; a judge that always
  said 5 would match me 24 times.
- The judge runs on demand, not on every PR, because it costs money and quota.

**What I'd do next.** A judge from another vendor when a key is available, and a second labelling batch that oversamples answers the judge scored
1-3, and a nightly judged run so the judged metrics get a spread too.
