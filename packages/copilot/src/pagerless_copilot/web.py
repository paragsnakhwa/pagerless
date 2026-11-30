"""A one-page web UI for Copilot: ask a question, see the cited answer and its sources.

    uv run python -m pagerless_copilot serve        # http://localhost:8100

``create_app`` takes a retriever and a model client, so tests run it without models.
"""

from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from pagerless_copilot.answer import AnswerConfig, answer_question
from pagerless_copilot.retrieval.pipeline import Retriever
from pagerless_copilot.retrieval.types import Mode
from pagerless_core import ModelClient
from pagerless_core.tracing import TracedModelClient

EXAMPLES = (
    "Postgres is out of connections, what do I check first?",
    "What did the GitLab 2017 database incident teach us about backups?",
    "How do I restart a stuck Sidekiq queue?",
    "What is the capital of France?",
)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class Source(BaseModel):
    ref: str
    title: str
    score: float
    cited: bool
    text: str


class AskResponse(BaseModel):
    answer: str
    abstained: bool
    abstain_reason: str | None
    citations: list[str]
    sources: list[Source]
    model: str | None
    cost_usd: float | None
    latency_ms: float


def create_app(
    retriever: Retriever, client: ModelClient, mode: Mode = Mode.HYBRID_RERANK
) -> FastAPI:
    """``mode=BM25`` serves keyword search only (no models); its scores aren't rerank logits,
    so the score-based abstention gate is off and the answer model decides to refuse."""
    app = FastAPI(title="Pagerless Copilot")
    config = AnswerConfig() if mode is Mode.HYBRID_RERANK else AnswerConfig(min_rerank_score=None)
    traced = TracedModelClient(client)

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/ask")
    def ask(req: AskRequest) -> AskResponse:  # sync: FastAPI runs it in a worker thread
        result = retriever.retrieve(req.question, mode)
        trace = answer_question(req.question, result, traced, config)
        cited = {c.render() for c in trace.answer.citations}
        sources = [
            Source(
                ref=h.chunk.citation().render(),
                title=" > ".join(h.chunk.section_path) or h.chunk.doc_id,
                score=round(h.score, 2),
                cited=h.chunk.citation().render() in cited,
                text=h.chunk.text[:600],
            )
            for h in result.hits
        ]
        c = trace.completion
        return AskResponse(
            answer=trace.answer.answer,
            abstained=trace.answer.abstained,
            abstain_reason=trace.abstain_reason,
            citations=sorted(cited),
            sources=sources,
            model=c.model if c else None,
            cost_usd=c.cost_usd if c else None,
            latency_ms=round(result.timings_ms.get("total", 0.0) + (c.latency_ms if c else 0.0)),
        )

    return app


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pagerless Copilot</title>
<style>
  :root { --ink:#1b2430; --mute:#5d6b7c; --line:#d9e0e8; --bg:#f5f7fa; --accent:#2457c5; --ok:#1d7a46; --warn:#a15c00; }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.5 system-ui,sans-serif; color:var(--ink); background:var(--bg); }
  main { max-width:760px; margin:0 auto; padding:28px 18px 60px; }
  h1 { font-size:22px; margin:0 0 2px; } .sub { color:var(--mute); margin:0 0 18px; }
  form { display:flex; gap:8px; }
  input[type=text] { flex:1; padding:10px 12px; font:inherit; border:1px solid var(--line); border-radius:8px; }
  button { padding:10px 16px; font:inherit; border:0; border-radius:8px; background:var(--accent); color:#fff; cursor:pointer; }
  button:disabled { opacity:.5; cursor:wait; }
  .ex { margin:10px 0 18px; display:flex; flex-wrap:wrap; gap:6px; }
  .ex a { font-size:13px; padding:3px 10px; border:1px solid var(--line); border-radius:99px; color:var(--mute); background:#fff; cursor:pointer; text-decoration:none; }
  .card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px 16px; margin-bottom:14px; }
  .answer { white-space:pre-wrap; }
  .badge { display:inline-block; font-size:12px; padding:2px 8px; border-radius:99px; margin-bottom:8px; }
  .b-ok { background:#e3f4ea; color:var(--ok); } .b-no { background:#fdf0dc; color:var(--warn); }
  .meta { color:var(--mute); font-size:12.5px; margin-top:10px; }
  h2 { font-size:13px; text-transform:uppercase; letter-spacing:.04em; color:var(--mute); margin:20px 0 8px; }
  .src { border-top:1px solid var(--line); padding:8px 0; } .src:first-child { border-top:0; }
  .ref { font:12.5px ui-monospace,monospace; color:var(--accent); }
  .cited { font-weight:600; } .src details summary { cursor:pointer; }
  .src pre { white-space:pre-wrap; font:12.5px/1.45 ui-monospace,monospace; color:var(--mute); margin:6px 0 0; }
</style></head><body><main>
<h1>Pagerless Copilot</h1>
<p class="sub">Ask about runbooks and postmortems. Every claim cites a source section, or it says it doesn't know.</p>
<form id="f"><input id="q" type="text" placeholder="e.g. Postgres is out of connections, what do I check first?" autofocus>
<button id="go">Ask</button></form>
<div class="ex" id="ex"></div>
<div id="out"></div>
<script>
const EXAMPLES = __EXAMPLES__;
const $ = (id) => document.getElementById(id);
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
for (const q of EXAMPLES) { const a = el("a", "", q); a.onclick = () => { $("q").value = q; ask(); }; $("ex").append(a); }
$("f").onsubmit = (e) => { e.preventDefault(); ask(); };
async function ask() {
  const question = $("q").value.trim(); if (!question) return;
  $("go").disabled = true; $("out").replaceChildren(el("p", "sub", "Searching and answering..."));
  try {
    const r = await fetch("/ask", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({question}) });
    if (!r.ok) throw new Error("HTTP " + r.status);
    show(await r.json());
  } catch (err) { $("out").replaceChildren(el("p", "sub", "Something went wrong: " + err.message)); }
  $("go").disabled = false;
}
function show(d) {
  const card = el("div", "card");
  card.append(el("span", "badge " + (d.abstained ? "b-no" : "b-ok"), d.abstained ? "Not in the docs (abstained)" : "Answer with citations"));
  card.append(el("div", "answer", d.answer));
  const bits = [d.latency_ms + " ms"];
  if (d.model) bits.push(d.model); else bits.push("no model call");
  if (d.cost_usd != null) bits.push("$" + d.cost_usd.toFixed(4));
  if (d.abstain_reason) bits.push("reason: " + d.abstain_reason);
  card.append(el("div", "meta", bits.join(" · ")));
  const out = [card, el("h2", "", "Sources retrieved (top " + d.sources.length + ")")];
  const box = el("div", "card");
  for (const s of d.sources) {
    const row = el("div", "src"), det = el("details"), sum = el("summary");
    sum.append(el("span", "ref" + (s.cited ? " cited" : ""), s.ref), el("span", "", "  " + s.title + (s.cited ? "  (cited)" : "") + "  score " + s.score));
    det.append(sum, el("pre", "", s.text)); row.append(det); box.append(row);
  }
  out.push(box); $("out").replaceChildren(...out);
}
</script></main></body></html>
""".replace("__EXAMPLES__", json.dumps(list(EXAMPLES)))
