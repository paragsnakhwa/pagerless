"""One-off: have a model write cache probes for the Bench golden questions.

For each golden question it writes
  paraphrase: same meaning, different wording        (a good cache SHOULD hit)
  near_miss:  same topic, asks something different   (a good cache must NOT hit)
Output: cache_probes.json, committed so the cache calibration is reproducible without the API.
Run: GEMINI_API_KEY=... uv run python packages/gateway/loadtest/make_probes.py
"""

from __future__ import annotations

import json
from pathlib import Path

from pagerless_core import ChatMessage, Role
from pagerless_core.gemini_client import GeminiModelClient

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = ROOT / "packages/bench/data/golden/v1.jsonl"
OUT = Path(__file__).with_name("cache_probes.json")

PROMPT = """For each numbered on-call question below, write two new questions.
- "paraphrase": exactly the same question in different words (same facts asked, same answer).
- "near_miss": a question about the same system or topic that asks for something DIFFERENT, so a
  correct answer to the original would be a wrong answer to this one.
Return only JSON: a list of {{"n": <number>, "paraphrase": "...", "near_miss": "..."}}.

{questions}"""


def main() -> None:
    items = [json.loads(line) for line in GOLDEN.read_text().splitlines() if line.strip()]
    client = GeminiModelClient(rpm=8)
    probes = []
    for start in range(0, len(items), 20):
        batch = items[start : start + 20]
        numbered = "\n".join(f"{i}. {it['question']}" for i, it in enumerate(batch))
        reply = client.complete_model(
            [ChatMessage(role=Role.USER, content=PROMPT.format(questions=numbered))],
            model_id="gemini-3.1-flash-lite",
            max_tokens=6000,
        ).text
        reply = reply.strip().removeprefix("```json").removesuffix("```").strip()
        for row in json.loads(reply):
            it = batch[int(row["n"])]
            probes.append(
                {
                    "id": it["id"],
                    "question": it["question"],
                    "paraphrase": row["paraphrase"],
                    "near_miss": row["near_miss"],
                }
            )
        print(f"{len(probes)}/{len(items)}")
    OUT.write_text(json.dumps(probes, indent=1) + "\n")


if __name__ == "__main__":
    main()
