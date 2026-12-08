# What Pagerless costs to run (Gemini API only, no self-hosted model)

Prices checked on **2026-12-07** from the vendor pages linked under each table. Anything
marked **estimate** is my assumption, not a number from a price page. Model-call costs use
numbers measured in this repo; everything else is list price, not a bill.

**The short answer.** If you drop the self-hosted model, the model bill is small (a few
dollars a month for a team). The rest of the platform is plain servers, and that is what
costs money. One small virtual machine running the Docker Compose stack is about **$20 to
$30 a month** for a small team. The same thing on a managed Kubernetes cluster is about
**$270 a month**, mostly because Kubernetes has fixed costs that do not shrink with usage.

## 1. What actually runs (plain words)

| Piece | What it is | Needs a server? | Memory (Compose limit) |
|---|---|---|---|
| Gateway | The one front door for model calls | Yes (a Python process) | about 1 GB if the semantic cache is on (loads a small embedding model) |
| Copilot | Search over runbooks, then a cited answer | Yes (Python process) | about 1 GB (embedding model + reranker) |
| Triage | The agent plus the alerts webhook | Yes (container) | 384 MB |
| Demo service | The fake checkout API we break on purpose | Demo only | 128 MB |
| Redis | Shared cache and rate-limit counters | Optional | 256 MB |
| Search index | LanceDB files and the BM25 index; built from the corpus, no database server | No, just disk (tens of MB) | included above |
| Prometheus + Alertmanager | Stores metrics, fires alerts | Yes | 256 MB + 64 MB |
| OTel Collector | Receives traces and metrics, forwards them | Yes | 128 MB |
| Phoenix | Trace viewer | Yes | 768 MB |
| Grafana | Dashboard | Yes | 512 MB |

Memory for the Gateway and Copilot rows are rough (not measured); the container limits come
from `deploy/docker-compose.yml`. The eight containers there add up to about 2.5 GB of limits.

## 2. Gemini API cost (the part you pay per use)

| Model | Used for | Input / output per 1M tokens | Source |
|---|---|---|---|
| `gemini-3.1-flash-lite` | Copilot answers (`copilot-answer`) | $0.25 / $1.50 | [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) |
| `gemini-3.5-flash` | Triage planner and judge (`triage-planner`, `judge`) | $1.50 / $9.00 | same page |

Our run notes call the planner "3.6 Flash" because that is what the API served; the price
page lists `gemini-3.5-flash`, so I use that. Prices in the Gateway code are the same ones
(`PRICES_PER_MTOK`). Cached input is 10% of the input price and batch is 50% off; we use
neither yet, so that is unused savings.

Measured in this repo, at list price:

| Action | Cost | Where measured |
|---|---|---|
| One Copilot answer (Flash-Lite) | **$0.0007 to $0.0008** | Bench cheap-vs-frontier run, Copilot README |
| One Triage run, one alert | **$0.02** | Triage README (45 runs) |
| One Triage run per **group** of alerts | **$0.026** (vs $0.169 per outage without grouping) | ADR 0011, 48-alert burst |
| Sift step on Gemini Flash instead of the fine-tuned model | **$3.17 per 1,000 alerts** (about $0.003 each) | Sift README |
| Full Bench judged run, 80 questions | roughly **$0.3 to $0.5** | PR 24 run was about $0.3 (cheap vs frontier check); **estimate** for a full judged run |

**Without a self-hosted model, Sift changes.** The fine-tuned Sift model runs on a laptop
for $0. If you go Gemini-only you have two choices: skip Sift (Triage then reads the raw
alert, and measured root-cause accuracy did not change with or without Sift), or send
Sift's job to Gemini Flash for about $0.003 per alert. But alert **grouping** uses Sift's
"suspected component" field. Grouping on plain alert labels instead lost one of five
outages in our replay (ADR 0011). So Gemini-only means either paying for Triage runs per
alert, or paying $0.003 per alert for Sift-on-Gemini so grouping still works.

## 3. Everything else, by scenario

### Scenario A: minimal (a laptop, one person, demos)

Run Compose on your own machine. Nothing to rent.

| Item | Monthly |
|---|---|
| Servers, Redis (in-memory), Prometheus, Phoenix, Grafana | $0 (your laptop) |
| Gemini: 200 Copilot questions + 20 incidents | about $0.7 (200 × $0.0008 + 20 × $0.026) |
| **Total** | **about $1** |

### Scenario B: small team on one VM (recommended)

Assume 10 engineers, 3,000 Copilot questions and 60 incident runs a month, plus 4 Bench
runs. One rented VM runs the whole Compose stack (8 containers, about 2.5 GB of limits, so
pick 8 GB RAM).

| Item | Monthly | Source |
|---|---|---|
| One VM, 8 GB class: Hetzner CX43 | **$18.49** (excl. tax) | [Hetzner price list](https://docs.hetzner.com/general/infrastructure-and-availability/price-adjustment/), effective 2026-06-15. I assume CX43 is 8 vCPU / 16 GB; check the spec before ordering |
| Traffic, disk, public IP, load balancer | $0 on one VM (Caddy or nginx for HTTPS on the same box); Hetzner includes traffic, check the plan | **estimate** |
| Redis | $0 (container on the VM) or Upstash free tier, 500K commands/month ([Upstash](https://upstash.com/pricing/redis)) | |
| Prometheus, Phoenix, Grafana | $0 (containers on the VM) | |
| Gemini: 3,000 × $0.0008 + 60 × $0.026 + 4 Bench runs × $0.5 | about **$6** | measured numbers above |
| **Total** | **about $25** | |

### Scenario C: the same, on managed Kubernetes (AWS EKS)

Same usage. This is what the Kubernetes layer would cost in production. We have not
deployed it to a cloud; the kind cluster in PR 31 is local and free.

| Item | Monthly | Source |
|---|---|---|
| EKS control plane, $0.10 per hour × 730 h | **$73** | [EKS pricing](https://aws.amazon.com/eks/pricing/) |
| 2 worker nodes (2 vCPU / 8 GB class), about $0.08 per hour each | about **$117** | **estimate**: typical on-demand EC2 pricing |
| Application load balancer: $0.0225 per hour + $0.008 per capacity unit-hour | about **$16 + $6** | [ELB pricing](https://aws.amazon.com/elasticloadbalancing/pricing/); the capacity units are an **estimate** for light traffic |
| Public IPv4 addresses, $0.005 per hour each, about 2 for the load balancer | about **$7** | [VPC pricing](https://aws.amazon.com/vpc/pricing/) |
| NAT gateway (so pods can reach Gemini): $0.045 per hour + $0.045 per GB | about **$33** + a few cents | VPC pricing page (its example is US East Ohio; I did not find the N. Virginia rate) |
| Redis: Upstash fixed plan | **$10** | Upstash |
| Disks for Prometheus and Phoenix | about **$5** | **estimate** |
| Grafana | $0 on the free Grafana Cloud tier (10k metric series, 50 GB logs, 50 GB traces, 3 users) or $0 self-hosted in the cluster | [Grafana pricing](https://grafana.com/products/cloud/pricing/) |
| Gemini | about **$6** | same as B |
| **Total** | **about $275** | |

Kubernetes is worth it when you need several Gateway replicas or autoscaling (PR 31 measured
one pod at 104 req/s and four pods at 154 req/s). Our traffic is nowhere near that. For a
small team, the 10x price difference buys nothing you can feel.

### What the pieces cost, ranked

1. Kubernetes fixed costs (control plane, nodes, NAT, load balancer): about $250 of the $275
   in scenario C. They cost the same at zero traffic.
2. The VM: $18 to $25 in scenario B.
3. Gemini: single digits to low tens of dollars, and it is the only part that grows with use.
4. Redis, observability, disk: $0 to $15.

## 4. Things people forget

- **Gemini free tier is 10 requests per minute.** The Gateway defaults to 120 on the paid tier;
  on the free tier set `PAGERLESS_GATEWAY_RPM` (and `PAGERLESS_GEMINI_RPM` for direct calls).
- **Spend cap.** We hit the cap on 2026-12-01. Set a monthly cap in AI Studio so a loop
  can't run up a bill; the Triage agent has its own step and token budgets.
- **Traffic out.** Calls to Gemini are small text; bandwidth is pennies. Phoenix traces
  store prompts, so disk grows; `PHOENIX_WORKING_DIR` lives on a volume.
- **Security is not free.** The Gateway and Triage pages have no login. On a VM, put them
  behind a reverse proxy with authentication or a private network (a VPN such as Tailscale).
- **Grafana and Phoenix are optional.** Drop both and the stack needs about 1.2 GB less.
- **Semantic cache.** Needs an embedding model in the Gateway process. Measured saving was
  37 to 52% on repeated questions, but the Copilot answer is only $0.0008, so at team scale
  the cache saves cents. Turn it on for rate-limit and latency reasons, not cost.
- **Cheaper levers not used yet:** batch pricing (50% off) for the judge, and prompt caching
  (cached input is 10% of the price) for the Triage planner's repeated instructions.

## 5. Assumptions

- Prices are list prices on 2026-12-07; taxes, support plans and free credits are not included.
- Token counts per query are those measured in the repo (80 Copilot questions, 45 Triage runs).
  Longer prompts or more tool calls raise Triage cost roughly linearly.
- 730 hours in a month.
- Items marked **estimate** have no source here; check them before you rely on them.
- Costs above are modeled from published vendor list prices and measured token counts in this repo rather than a live cloud billing statement.
