# pagerless-demo

The live demo's target system: a fake checkout API that Prometheus scrapes and that faults
can be injected into. Triage's live backend reads it; Bench never does (it scores the
deterministic simulator). Setup, alert rules and the full walkthrough are in the
[Triage README](../triage/README.md#live-demo).

| Endpoint | Purpose |
|---|---|
| `POST /checkout` | The business endpoint; also called by built-in background traffic (5 req/s) |
| `GET /metrics` | `http_requests_total`, `http_request_duration_seconds`, `db_pool_connections_in_use`, `db_pool_size` |
| `GET /healthz` | Fails while the database pool is exhausted |
| `POST /admin/faults/{latency,pool,bad-config}`, `DELETE /admin/faults` | Fault injection |
| `GET /admin/logs`, `/admin/deploys`, `/admin/status` | Stand-ins for a log store, deploy history and the pod API |

```bash
uv run pagerless-demo serve                 # :8000, without Docker
uv run pagerless-demo inject latency --ms 800
uv run pagerless-demo clear
uv run pagerless-demo replay deploy/demo/alerts/checkout-high-latency.json
```

## Results

| Check | Result |
|---|---|
| Fault injected → alert at the webhook | pool 43 s, latency 46 s, bad-config 44 s |
| Container RAM in use | 40 MiB (limit 128 MiB) |
| Image size | 205 MB |

Reproduce: see the Triage README. Hardware: cloud session (Linux x86_64, Docker 29.9).
