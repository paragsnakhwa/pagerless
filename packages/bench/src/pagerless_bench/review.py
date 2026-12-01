# ruff: noqa: E501  (the HTML template at the bottom has long JS lines)
"""Self-contained HTML sheets for the two human jobs Bench needs.

1. ``golden-review.html``: accept / fix / reject each golden question.
2. ``answer-labels.html``: grade ~25 Copilot answers with the judge's rubric, blind to the
   judge's own scores. ``bench judge-agreement`` then compares the two.

Each sheet is one offline file: open it in a browser, work, press Export, hand back the JSON.
Progress autosaves in the browser (localStorage) so closing the tab loses nothing.
"""

from __future__ import annotations

import json
import random
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path

from pagerless_bench.schema import GoldenItem

# How the 25 answers are split. Enough unanswerable and multi-hop cases to see where a judge
# is most likely to be wrong, without a tiny category dominating the kappa.
LABEL_QUOTA = {
    "runbook_lookup": 6,
    "postmortem_fact": 6,
    "symptom_to_cause": 5,
    "multi_hop": 4,
    "unanswerable": 4,
}

_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def load_corpus(corpus_dir: Path) -> dict[str, dict[str, str]]:
    """doc_id -> {title, url, text} for every markdown doc in the corpus."""
    docs: dict[str, dict[str, str]] = {}
    for path in sorted(corpus_dir.glob("*/*.md")):
        raw = path.read_text(encoding="utf-8")
        meta: dict[str, str] = {}
        m = _FRONT.match(raw)
        if m:
            for line in m.group(1).splitlines():
                key, _, val = line.partition(":")
                meta[key.strip()] = val.strip()
            raw = raw[m.end() :]
        doc_id = meta.get("doc_id", path.stem)
        docs[doc_id] = {
            "title": meta.get("title", doc_id),
            "url": meta.get("source_url", ""),
            "text": raw.strip(),
        }
    return docs


def sample_for_labeling(
    rows: Sequence[Mapping[str, object]], seed: int = 0
) -> list[Mapping[str, object]]:
    """Stratified, reproducible sample, shuffled so category order does not hint at the answer."""
    rng = random.Random(seed)
    by_cat: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for r in sorted(rows, key=lambda r: str(r["id"])):
        by_cat[str(r["category"])].append(r)
    picked: list[Mapping[str, object]] = []
    for cat, quota in LABEL_QUOTA.items():
        pool = by_cat.get(cat, [])
        picked += rng.sample(pool, min(quota, len(pool)))
    rng.shuffle(picked)
    return picked


def golden_payload(
    items: Sequence[GoldenItem], docs: Mapping[str, Mapping[str, str]]
) -> dict[str, object]:
    return {
        "kind": "golden",
        "items": [
            {
                "id": it.id,
                "category": it.category.value,
                "difficulty": it.difficulty.value,
                "split": it.split.value,
                "question": it.question,
                "reference_answer": it.reference_answer,
                "notes": it.provenance.notes,
                "sources": [
                    {"doc_id": s.doc_id, "relevance": s.relevance, "evidence": s.evidence}
                    for s in it.sources
                ],
            }
            for it in items
        ],
        "docs": docs,
    }


def answers_payload(
    rows: Sequence[Mapping[str, object]], items: Sequence[GoldenItem]
) -> dict[str, object]:
    ref = {it.id: it for it in items}
    out = []
    for r in rows:
        it = ref[str(r["id"])]
        out.append(
            {
                "id": it.id,
                "category": it.category.value,
                "question": it.question,
                "reference_answer": it.reference_answer,
                "answer": r["answer"],
                "contexts": r.get("contexts", []),
            }
        )
    return {"kind": "answers", "items": out}


def render(payload: Mapping[str, object], title: str) -> str:
    data = json.dumps(payload).replace("</", "<\\/")
    return _TEMPLATE.replace("__TITLE__", title).replace("__DATA__", data)


def write_sheets(
    out_dir: Path,
    items: Sequence[GoldenItem],
    corpus_dir: Path,
    run_rows: Sequence[Mapping[str, object]] | None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    docs = load_corpus(corpus_dir)
    written = []
    gp = out_dir / "golden-review.html"
    gp.write_text(render(golden_payload(items, docs), "Golden set review"), encoding="utf-8")
    written.append(gp)
    if run_rows:
        sample = sample_for_labeling(run_rows)
        ap = out_dir / "answer-labels.html"
        ap.write_text(render(answers_payload(sample, items), "Answer labelling"), encoding="utf-8")
        written.append(ap)
    return written


_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#fafafa;--fg:#1c1c1e;--mut:#666;--card:#fff;--line:#ddd;--ok:#1a7f37;--fix:#b26a00;--bad:#c62828;--acc:#2457d6}
@media(prefers-color-scheme:dark){:root{--bg:#161618;--fg:#eee;--mut:#9a9a9f;--card:#1f1f22;--line:#38383c;--acc:#7aa2ff}}
body{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;background:var(--card);border-bottom:1px solid var(--line);padding:10px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;z-index:5}
header h1{font-size:16px;margin:0}main{max-width:900px;margin:0 auto;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin:0 0 16px}
.card.done{border-left:5px solid var(--ok)}
.meta{color:var(--mut);font-size:12px}.q{font-size:17px;font-weight:600;margin:6px 0}
.lbl{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--mut);margin-top:10px}
.box{background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px 10px;white-space:pre-wrap}
details{margin:6px 0}summary{cursor:pointer;color:var(--acc)}
pre{white-space:pre-wrap;max-height:320px;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px;font-size:13px}
mark{background:#ffe38a;color:#000}
.choices{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;align-items:center}
.choices label{border:1px solid var(--line);border-radius:6px;padding:4px 12px;cursor:pointer}
.choices input{margin-right:4px}
textarea{width:100%;box-sizing:border-box;margin-top:8px;font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px}
button,select,input[type=search]{font:inherit;padding:4px 10px;border-radius:6px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
button.primary{background:var(--acc);color:#fff;border-color:var(--acc)}
.help{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 16px;margin-bottom:16px}
.help li{margin:3px 0}.rubric{color:var(--mut);font-size:13px}
</style></head><body>
<header><h1 id="ttl"></h1><span id="prog" class="meta"></span>
<select id="filter"></select><button id="search-btn" style="display:none">Search corpus</button>
<button class="primary" id="export">Export results (.json)</button></header>
<main><div id="help" class="help"></div><div id="search-box" class="help" style="display:none">
<input type="search" id="sq" placeholder="words to find in any runbook or postmortem" style="width:70%"> <span class="meta">all words must match</span><div id="sres"></div></div>
<div id="list"></div></main>
<script id="data" type="application/json">__DATA__</script>
<script>
const D=JSON.parse(document.getElementById('data').textContent),K=D.kind,KEY='pagerless-'+K;
let S={};try{S=JSON.parse(localStorage.getItem(KEY)||'{}')}catch(e){}
const save=()=>{try{localStorage.setItem(KEY,JSON.stringify(S))}catch(e){}};
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const st=id=>S[id]||(S[id]={});
const done=it=>K==='golden'?!!st(it.id).decision:(st(it.id).correctness&&st(it.id).faithful&&st(it.id).abstained);
$('ttl').textContent=K==='golden'?'Golden set review':'Answer labelling';
$('help').innerHTML=K==='golden'?
`<b>For each question, ask:</b><ol>
<li>Would a real on-call engineer plausibly ask this? (Vague, odd or trick questions: Fix or Reject.)</li>
<li>Is the <i>reference answer</i> correct, and does the source passage back it up? Open the source and check.</li>
<li>Are the listed sources right? Is a doc missing that also answers it? Use <b>Search corpus</b> above.</li>
<li><b>Unanswerable</b> items: use Search corpus to confirm no doc really answers it. If one does, Reject.</li></ol>
<b>Accept</b> = good as is. <b>Fix</b> = good idea, but say in the note what to change. <b>Reject</b> = drop it. Your work saves automatically in this browser; press <b>Export</b> when done (or any time) and send me the file.`:
`<b>Read the question, the reference answer, then the assistant's answer. Grade only from the <i>retrieved context</i> shown (open it); your own knowledge does not count.</b>
<ul><li><b>Correctness 1-5</b>: how well the answer agrees with the reference. 5 = same substance, nothing wrong; 3 = partly right or missing key steps; 1 = wrong or contradicts it. For an unanswerable question, 5 = a clean "not in the docs", 1 = a confident invented answer.</li>
<li><b>Faithful</b>: Yes only if <i>every</i> factual claim in the answer is stated or clearly implied by the retrieved context. One unsupported claim = No. A clean refusal is Yes.</li>
<li><b>Abstained</b>: did the assistant decline to answer (said it can't from the sources)?</li></ul>
You are not shown the judge's scores on purpose. Progress saves automatically; press <b>Export</b> when done.`;
const fl=$('filter');fl.innerHTML='<option value="all">All</option><option value="todo">To do</option><option value="done">Done</option>'+
(K==='golden'?'<option value="fix">Marked Fix</option><option value="reject">Marked Reject</option>':'');
function hl(text,ev){let t=esc(text);if(ev&&ev.length>8){const e=esc(ev);t=t.split(e).join('<mark>'+e+'</mark>')}return t}
function radios(id,name,opts){return opts.map(([v,l])=>`<label><input type="radio" name="${name}-${id}" data-id="${id}" data-f="${name}" value="${v}" ${String(st(id)[name])===String(v)?'checked':''}>${l}</label>`).join('')}
function card(it){
 const s=st(it.id);let h=`<div class="card ${done(it)?'done':''}" id="c-${it.id}"><div class="meta">${esc(it.id)} · ${esc(it.category)}${it.difficulty?' · '+esc(it.difficulty):''}${it.split?' · '+esc(it.split):''}</div><div class="q">${esc(it.question)}</div>
 <div class="lbl">Reference answer</div><div class="box">${esc(it.reference_answer)}</div>`;
 if(K==='golden'){
  if(it.notes)h+=`<div class="meta">Note: ${esc(it.notes)}</div>`;
  h+=`<div class="lbl">Sources (relevance 3 = main answer, 1 = loosely related)</div>`;
  if(!it.sources.length)h+=`<div class="box">None: this question should NOT be answerable from the corpus. Use Search corpus to check.</div>`;
  for(const src of it.sources){const d=D.docs[src.doc_id];
   h+=`<details><summary>${esc(src.doc_id)} · relevance ${src.relevance}${d?' · '+esc(d.title):' · (doc not found)'}</summary>${d&&d.url?`<div class="meta"><a href="${esc(d.url)}" target="_blank" rel="noopener">original page</a></div>`:''}${src.evidence?`<div class="meta">Quoted evidence is highlighted.</div>`:''}<pre>${d?hl(d.text,src.evidence):''}</pre></details>`}
  h+=`<div class="choices">${radios(it.id,'decision',[['accept','✔ Accept'],['fix','✎ Fix'],['reject','✖ Reject']])}</div>
  <textarea rows="2" data-id="${it.id}" data-f="note" placeholder="Note (required for Fix: what should change? e.g. a better question, a corrected answer, a missing source doc)">${esc(s.note||'')}</textarea>`;
 }else{
  h+=`<div class="lbl">Assistant answer</div><div class="box">${esc(it.answer)}</div>
  <details><summary>Retrieved context (${it.contexts.length} passages)</summary>${it.contexts.map(c=>`<div class="meta">[${esc(c.doc_id)}]</div><pre>${esc(c.text)}</pre>`).join('')}</details>
  <div class="choices"><b>Correctness</b> ${radios(it.id,'correctness',[1,2,3,4,5].map(n=>[n,n]))}</div>
  <div class="choices"><b>Faithful</b> ${radios(it.id,'faithful',[['yes','Yes'],['no','No']])} &nbsp; <b>Abstained</b> ${radios(it.id,'abstained',[['yes','Yes'],['no','No']])}</div>
  <textarea rows="1" data-id="${it.id}" data-f="note" placeholder="Optional note: which claim was unsupported, or why you gave that score">${esc(s.note||'')}</textarea>`;
 }
 return h+'</div>'}
function render(){
 const f=fl.value,list=D.items.filter(it=>f==='all'||(f==='todo'&&!done(it))||(f==='done'&&done(it))||(f==='fix'&&st(it.id).decision==='fix')||(f==='reject'&&st(it.id).decision==='reject'));
 $('list').innerHTML=list.map(card).join('')||'<div class="meta">Nothing here.</div>';
 const n=D.items.filter(done).length;$('prog').textContent=n+' of '+D.items.length+' done'}
$('list').addEventListener('change',e=>{const t=e.target;if(!t.dataset.id)return;st(t.dataset.id)[t.dataset.f]=t.value;save();
 const it=D.items.find(i=>i.id===t.dataset.id),c=$('c-'+it.id);if(c)c.classList.toggle('done',!!done(it));
 const n=D.items.filter(done).length;$('prog').textContent=n+' of '+D.items.length+' done'});
$('list').addEventListener('input',e=>{const t=e.target;if(t.tagName==='TEXTAREA'){st(t.dataset.id)[t.dataset.f]=t.value;save()}});
fl.onchange=render;
$('export').onclick=()=>{
 const labels=D.items.map(it=>{const s=st(it.id);return K==='golden'?{id:it.id,decision:s.decision||null,note:s.note||''}:
  {id:it.id,correctness:s.correctness?+s.correctness:null,faithful:s.faithful?s.faithful==='yes':null,abstained:s.abstained?s.abstained==='yes':null,note:s.note||''}});
 const missing=labels.filter(l=>K==='golden'?!l.decision:(l.correctness==null||l.faithful==null||l.abstained==null)).length;
 if(missing&&!confirm(missing+' items are not finished. Export anyway?'))return;
 const blob=new Blob([JSON.stringify({kind:K,exported:new Date().toISOString(),labels},null,2)],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=K==='golden'?'golden-review-labels.json':'answer-labels.json';a.click()};
if(K==='golden'){$('search-btn').style.display='';$('search-btn').onclick=()=>{const b=$('search-box');b.style.display=b.style.display==='none'?'':'none'};
 $('sq').oninput=e=>{const w=e.target.value.toLowerCase().split(/\s+/).filter(x=>x.length>1);if(!w.length){$('sres').innerHTML='';return}
  const res=[];for(const [id,d] of Object.entries(D.docs)){const t=d.text.toLowerCase();if(w.every(x=>t.includes(x)||id.includes(x))){const i=t.indexOf(w[0]);res.push(`<div><b>${esc(id)}</b> · ${esc(d.title)}<div class="meta">…${esc(d.text.slice(Math.max(0,i-60),i+120))}…</div></div>`)}}
  $('sres').innerHTML=(res.length+' docs match')+res.slice(0,15).join('')}}
render();
</script></body></html>
"""
