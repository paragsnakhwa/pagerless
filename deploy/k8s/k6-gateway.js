// Closed-loop load on the Gateway's `loadtest` route (the in-cluster model stub, 0.3 s per
// answer). k6 is Go and far cheaper per request than the Python load generator, so it can
// push one node's Gateway pods to their CPU limit. Run by deploy/k8s/capacity.sh.
import http from "k6/http";
import { check } from "k6";

export const options = {
  vus: Number(__ENV.VUS || 200),
  duration: __ENV.DURATION || "60s",
  summaryTrendStats: ["p(50)", "p(95)", "p(99)"],
};

const words = "postgres pool exhausted latency spike error runbook rollback deploy timeout".split(" ");

export default function () {
  let q = "On-call question:";
  for (let i = 0; i < 40; i++) q += " " + words[Math.floor(Math.random() * words.length)];
  const r = http.post(
    "http://gateway:8090/v1/chat/completions",
    JSON.stringify({ model: "loadtest", max_tokens: 64,
                     messages: [{ role: "user", content: q + " #" + Math.random() }] }),
    { headers: { "content-type": "application/json", "x-client-id": `vu-${__VU % 16}` } },
  );
  check(r, { ok: (res) => res.status === 200 });
}
