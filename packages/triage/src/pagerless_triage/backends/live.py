"""Live backend for the demo: real Prometheus metrics plus the demo service's admin API.

Metrics come from Prometheus's HTTP API. Logs, deploys and pod state come from the
checkout service's ``/admin`` endpoints, which stand in for a log store, a deploy history
and the Kubernetes pod API (the Kubernetes stretch replaces the pod part with kubectl).

Service names are checked against a fixed map before they go into a PromQL string, so the
agent can't inject query text.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping

import httpx

from pagerless_triage.backends.base import UnknownServiceError, log_matches, summarize
from pagerless_triage.models import (
    METRIC_UNITS,
    Deploy,
    DeployList,
    LogLine,
    LogResult,
    MetricName,
    MetricPoint,
    MetricSeries,
    PodList,
    PodStatus,
)

PROMQL: Mapping[MetricName, str] = {
    "latency_p95_ms": (
        "1000 * histogram_quantile(0.95, sum by (le) "
        '(rate(http_request_duration_seconds_bucket{{service="{s}"}}[1m])))'
    ),
    "error_rate": (
        'sum(rate(http_requests_total{{service="{s}",status=~"5.."}}[1m])) '
        '/ sum(rate(http_requests_total{{service="{s}"}}[1m]))'
    ),
    "request_rate": 'sum(rate(http_requests_total{{service="{s}"}}[1m]))',
    "db_pool_utilization": (
        'max(db_pool_connections_in_use{{service="{s}"}} / db_pool_size{{service="{s}"}})'
    ),
}

MAX_POINTS = 60
"""Points per series returned to the agent; the step grows with the window."""


class LiveBackend:
    def __init__(
        self,
        prometheus_url: str,
        services: Mapping[str, str],
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """``services`` maps a service name to the base URL of its admin API."""
        self._prom = prometheus_url.rstrip("/")
        self._services = dict(services)
        self._client = client or httpx.AsyncClient(timeout=10)

    @property
    def services(self) -> tuple[str, ...]:
        return tuple(self._services)

    def _admin(self, service: str) -> str:
        try:
            return self._services[service].rstrip("/")
        except KeyError:
            raise UnknownServiceError(
                f"unknown service {service!r}; known: {', '.join(self.services)}"
            ) from None

    async def query_metrics(
        self, service: str, metric: MetricName, window_minutes: int
    ) -> MetricSeries:
        self._admin(service)  # validates the name before it reaches PromQL
        end = time.time()
        start = end - window_minutes * 60
        step = max(5.0, window_minutes * 60 / MAX_POINTS)
        r = await self._client.get(
            f"{self._prom}/api/v1/query_range",
            params={
                "query": PROMQL[metric].format(s=service),
                "start": start,
                "end": end,
                "step": step,
            },
        )
        r.raise_for_status()
        result = r.json()["data"]["result"]
        values = result[0]["values"] if result else []
        points = tuple(
            MetricPoint(ts=float(ts), value=float(v))
            for ts, v in values
            if math.isfinite(float(v))  # 0/0 (no traffic) comes back as NaN
        )
        latest, peak = summarize([p.value for p in points])
        return MetricSeries(
            service=service,
            metric=metric,
            unit=METRIC_UNITS[metric],
            points=points,
            latest=latest,
            max=peak,
        )

    async def search_logs(
        self, service: str, query: str, window_minutes: int, limit: int
    ) -> LogResult:
        r = await self._client.get(
            f"{self._admin(service)}/admin/logs",
            params={"since_s": window_minutes * 60, "limit": 2000},
        )
        r.raise_for_status()
        hits = [LogLine.model_validate(x) for x in r.json() if log_matches(query, x["message"])]
        return LogResult(
            service=service, query=query, lines=tuple(hits[-limit:]), truncated=len(hits) > limit
        )

    async def list_recent_deploys(self, service: str, hours: int) -> DeployList:
        r = await self._client.get(
            f"{self._admin(service)}/admin/deploys", params={"since_s": hours * 3600}
        )
        r.raise_for_status()
        return DeployList(
            service=service, deploys=tuple(Deploy.model_validate(d) for d in r.json())
        )

    async def get_pod_status(self, service: str) -> PodList:
        r = await self._client.get(f"{self._admin(service)}/admin/status")
        r.raise_for_status()
        s = r.json()
        pod = PodStatus(
            name=s["name"],
            service=service,
            phase=s["phase"],
            ready=s["ready"],
            restarts=s["restarts"],
            detail=(
                f"config {s['config_version']}, db pool {s['db_pool_in_use']}/"
                f"{s['db_pool_size']} in use, up {s['uptime_s'] / 60:.0f} min"
            ),
        )
        return PodList(service=service, pods=(pod,))
