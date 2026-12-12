"""A one-page web UI for the alerts webhook, served at ``GET /``.

It uses the webhook's existing JSON API: ``POST /alerts`` to send a sample alert,
``GET /incidents`` (polled) to show progress, ``POST /incidents/{id}/decisions`` for the
approve / reject buttons. Alert and log text is untrusted, so the page only ever sets
``textContent``, never HTML. With the durable executor on, ``GET /actions`` (polled) shows each
approved action's run status.
"""

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pagerless Triage</title>
<style>
  :root { --ink:#1b2430; --mute:#5d6b7c; --line:#d9e0e8; --bg:#f5f7fa; --accent:#2457c5; --ok:#1d7a46; --bad:#b3261e; --warn:#a15c00; }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.5 system-ui,sans-serif; color:var(--ink); background:var(--bg); }
  main { max-width:820px; margin:0 auto; padding:28px 18px 60px; }
  h1 { font-size:22px; margin:0 0 2px; } .sub { color:var(--mute); margin:0 0 16px; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:18px; }
  button { padding:8px 14px; font:inherit; border:0; border-radius:8px; background:var(--accent); color:#fff; cursor:pointer; }
  button.no { background:#fff; color:var(--bad); border:1px solid var(--bad); }
  button.yes { background:var(--ok); }
  .card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px 16px; margin-bottom:14px; }
  .head { display:flex; justify-content:space-between; gap:10px; align-items:baseline; }
  .name { font-weight:600; } .mono { font:12.5px ui-monospace,monospace; color:var(--mute); }
  .badge { font-size:12px; padding:2px 9px; border-radius:99px; background:#e8edf5; color:var(--accent); white-space:nowrap; }
  .awaiting_approval { background:#fdf0dc; color:var(--warn); } .done { background:#e3f4ea; color:var(--ok); } .failed { background:#fbe4e2; color:var(--bad); }
  h3 { font-size:12.5px; text-transform:uppercase; letter-spacing:.04em; color:var(--mute); margin:14px 0 4px; }
  ul { margin:4px 0; padding-left:20px; }
  .prop { border:1px solid var(--line); border-radius:8px; padding:10px 12px; margin:8px 0; }
  .prop .act { display:flex; gap:8px; margin-top:8px; align-items:center; }
  .chosen { font-size:13px; font-weight:600; } .meta { color:var(--mute); font-size:12.5px; margin-top:10px; }
  .empty { color:var(--mute); text-align:center; padding:30px 0; }
</style></head><body><main>
<h1>Pagerless Triage</h1>
<p class="sub">An alert comes in, the agent investigates with read-only tools, and a human approves or rejects what it proposes. Approved actions are simulated, or run with retries and undo steps when the durable executor is on.</p>
<div class="bar"><span class="mono">Send a sample alert:</span><span id="samples"></span></div>
<div id="list"></div>
<script>
const SAMPLES = {
  "DB pool exhausted": {alertname:"CheckoutDBPoolSaturated", component:"db-pool", severity:"critical", summary:"checkout database connection pool saturated"},
  "High latency": {alertname:"CheckoutHighLatency", component:"api", severity:"warning", summary:"checkout p95 latency above 500 ms"},
  "Bad config deploy": {alertname:"CheckoutHighErrorRate", component:"payments", severity:"critical", summary:"checkout error rate above 5%"},
};
const $ = (id) => document.getElementById(id);
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
for (const [label, a] of Object.entries(SAMPLES)) {
  const b = el("button", "", label); b.onclick = () => send(a); $("samples").append(b, " ");
}
async function send(a) {
  const fp = Math.random().toString(16).slice(2, 18);
  await fetch("/alerts", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
    status: "firing", receiver: "ui",
    alerts: [{ status: "firing", labels: {alertname: a.alertname, component: a.component, service: "checkout", severity: a.severity},
               annotations: {summary: a.summary}, startsAt: new Date().toISOString(), fingerprint: fp }] }) });
  refresh();
}
async function decide(id, answers) {
  await fetch("/incidents/" + encodeURIComponent(id) + "/decisions", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({approve: answers}) });
  refresh();
}
const pending = {};  // incident id -> answers chosen so far (kept across polls)
const open = {};     // incident id -> is the evidence list expanded
function propText(p) { return p.kind.replaceAll("_", " ") + " " + p.target; }
let runs = {};       // durable run id -> run (from GET /actions)
function decisionText(x) {
  if (!x.approved) return "Rejected: " + propText(x.proposal);
  if (!x.run_id) return x.simulated || "approved: " + propText(x.proposal);
  const run = runs[x.run_id];
  if (!run) return propText(x.proposal) + ": queued (" + x.run_id + ")";
  const done = run.steps.filter((s) => s.status === "done").length;
  let t = propText(x.proposal) + ": " + run.status + " (" + done + "/" + run.steps.length + " steps";
  if (run.claims > 1) t += ", recovered by another worker";
  t += ")";
  if (run.error) t += " - " + run.error;
  return t;
}
function render(rec) {
  const card = el("div", "card"), head = el("div", "head");
  head.append(el("span", "name", rec.alertname || "alert"), el("span", "badge " + rec.triage, rec.triage.replaceAll("_", " ")));
  card.append(head);
  if (rec.incident) card.append(el("div", "mono", rec.incident.service + " · " + rec.incident.severity + " · " + rec.incident.symptom));
  if (rec.error) card.append(el("div", "meta", "Error: " + rec.error));
  if (rec.triage === "investigating") card.append(el("div", "meta", "Investigating with tools..."));
  if (rec.triage === "grouped") card.append(el("div", "meta", "Same outage as " + rec.group_of + ": covered by that investigation, no extra model call."));
  if (rec.triage === "noise") card.append(el("div", "meta", "Info-level alert: skipped, no model call."));
  if (rec.grouped && rec.grouped.length) card.append(el("div", "meta", "Also covers " + rec.grouped.length + " grouped alert(s)."));
  if (rec.triage === "off") card.append(el("div", "meta", "Alert recorded. The agent is off (start the webhook with --agent to investigate)."));
  if (rec.triage === "awaiting_approval") {
    card.append(el("h3", "", "Proposed actions: your call"));
    const ans = pending[rec.id] ||= rec.proposals.map(() => null);
    rec.proposals.forEach((p, i) => {
      const box = el("div", "prop");
      box.append(el("div", "name", propText(p)), el("div", "", p.reason));
      if (p.citations.length) box.append(el("div", "mono", p.citations.map((c) => c.section ? "[" + c.doc_id + "#" + c.section + "]" : "[" + c.doc_id + "]").join(" ")));
      const act = el("div", "act");
      const yes = el("button", "yes", "Approve"), no = el("button", "no", "Reject");
      yes.onclick = () => { ans[i] = true; update(); }; no.onclick = () => { ans[i] = false; update(); };
      act.append(yes, no);
      if (ans[i] !== null) act.append(el("span", "chosen", ans[i] ? "approved" : "rejected"));
      box.append(act); card.append(box);
    });
    const go = el("button", "", "Submit decisions");
    go.disabled = ans.some((a) => a === null); go.onclick = () => { decide(rec.id, ans); delete pending[rec.id]; };
    card.append(go, el("span", "meta", "  Unanswered proposals block submit."));
  }
  const r = rec.result;
  if (r) {
    const d = r.diagnosis;
    card.append(el("h3", "", "Diagnosis (confidence " + Math.round(d.confidence * 100) + "%)"), el("div", "", d.root_cause));
    if (d.evidence.length) { const ul = el("ul"); for (const e of d.evidence) ul.append(el("li", "", e)); card.append(el("h3", "", "Evidence"), ul); }
    if (d.citations.length) card.append(el("div", "mono", "cites " + d.citations.map((c) => c.section ? "[" + c.doc_id + "#" + c.section + "]" : "[" + c.doc_id + "]").join(" ")));
    if (r.decisions.length) { const ul = el("ul"); for (const x of r.decisions) ul.append(el("li", "", decisionText(x))); card.append(el("h3", "", "What happened"), ul); }
    for (const x of r.dropped) card.append(el("div", "meta", "Blocked by guard: " + propText(x.proposal) + " (" + x.reason + ")"));
    if (r.injection_flags.length) card.append(el("div", "meta", "Instruction-like text found in logs and ignored: " + r.injection_flags.length));
    const u = r.usage;
    card.append(el("div", "meta", r.steps + " steps · " + r.tool_calls + " tool calls · " + (r.wall_ms / 1000).toFixed(1) + " s" + (u.cost_usd != null ? " · $" + u.cost_usd.toFixed(4) : "")));
  }
  return card;
}
let last = [];
function update() { $("list").replaceChildren(...(last.length ? last.map(render) : [el("div", "empty", "No incidents yet. Send a sample alert above, or inject a fault into the demo service.")])); }
async function refresh() {
  try { last = (await (await fetch("/incidents")).json()).reverse(); } catch (e) { return; }
  try { const a = await fetch("/actions"); if (a.ok) runs = Object.fromEntries((await a.json()).map((r) => [r.id, r])); } catch (e) {}
  update();
}
refresh(); setInterval(() => { if (!document.querySelector(".prop")) refresh(); }, 2000);
</script></main></body></html>
"""
