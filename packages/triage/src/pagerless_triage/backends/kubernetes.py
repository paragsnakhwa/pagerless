"""Kubernetes backend: real pods, pod logs and events, read through the Kubernetes API.

Used when the Triage webhook runs inside the kind cluster (``PAGERLESS_KUBE_NAMESPACE`` set).
Pod state, logs and events come from the cluster; metrics and deploys still come from the
wrapped backend (Prometheus and the demo's deploy history).

Read-only holds in three places, so no single mistake opens a write path:

1. ``KubeAPI`` has one method, ``get``. There is no code here that sends anything else.
2. The service account's Role (``deploy/helm/pagerless/templates/triage-rbac.yaml``) grants
   only ``get`` and ``list`` on ``pods``, ``pods/log`` and ``events``, in one namespace
   (``pagerless-sandbox``). Even a bug here can't touch Secrets, Deployments or another
   namespace; the API server refuses.
3. Service names are checked against the wrapped backend's fixed list before they reach a
   label selector, and pod names come from the API, never from the model.

Log and event text is untrusted (the workload writes it), so results are marked like the
other log tools.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from pagerless_triage.backends.base import Backend, UnknownServiceError, log_matches
from pagerless_triage.models import (
    ClusterEvent,
    DeployList,
    EventList,
    LogLine,
    LogResult,
    MetricName,
    MetricSeries,
    PodList,
    PodStatus,
)

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
SERVICE_LABEL = "app.kubernetes.io/name"
"""Pods of service ``checkout`` carry ``app.kubernetes.io/name=checkout``."""
MAX_PODS = 5
"""Pods per service whose logs are read; the demo has one."""
MAX_LOG_LINES = 2000

Level = Literal["DEBUG", "INFO", "WARN", "ERROR"]
_LEVELS: dict[str, Level] = {
    "DEBUG": "DEBUG", "INFO": "INFO", "WARN": "WARN", "WARNING": "WARN", "ERROR": "ERROR",
    "CRITICAL": "ERROR", "FATAL": "ERROR",
}  # fmt: skip


class KubeAPI:
    """The smallest Kubernetes API client that works: GET with the pod's service account."""

    def __init__(
        self,
        base_url: str,
        token: str | Path | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """``token`` is a string, or a file read on every call (projected service-account
        tokens are rotated on disk)."""
        self._base = base_url.rstrip("/")
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=10)

    @classmethod
    def in_cluster(cls) -> KubeAPI:
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        client = httpx.AsyncClient(timeout=10, verify=str(SA_DIR / "ca.crt"))
        return cls(f"https://{host}:{port}", SA_DIR / "token", client)

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            return {}
        token = self._token.read_text().strip() if isinstance(self._token, Path) else self._token
        return {"Authorization": f"Bearer {token}"}

    async def get(self, path: str, params: dict[str, str | int] | None = None) -> httpx.Response:
        r = await self._client.get(self._base + path, params=params, headers=self._headers())
        r.raise_for_status()
        return r

    async def get_json(self, path: str, params: dict[str, str | int] | None = None) -> Any:
        return (await self.get(path, params)).json()


def parse_ts(value: str | None) -> float | None:
    """RFC 3339 from the API (``2026-12-07T22:00:01.123456789Z``) to Unix seconds."""
    if not value:
        return None
    head, _, frac = value.rstrip("Z").partition(".")
    dt = datetime.fromisoformat(head + "+00:00")
    return dt.timestamp() + (float("0." + frac) if frac else 0.0)


def parse_log_line(raw: str) -> LogLine | None:
    """A ``timestamps=true`` log line: ``<RFC 3339> [LEVEL] message``. Level defaults to INFO."""
    stamp, _, rest = raw.partition(" ")
    try:
        ts = parse_ts(stamp)
    except ValueError:
        return None
    if ts is None:
        return None
    word, _, message = rest.partition(" ")
    level = _LEVELS.get(word.strip("[]:").upper())
    return LogLine(ts=ts, level=level or "INFO", message=message if level else rest)


def pod_status(service: str, pod: dict[str, Any], app_detail: str = "") -> PodStatus:
    meta, status = pod.get("metadata", {}), pod.get("status", {})
    containers = status.get("containerStatuses") or []
    ready = any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in status.get("conditions") or []
    )
    notes: list[str] = []
    for c in containers:
        if waiting := (c.get("state") or {}).get("waiting"):
            notes.append(f"{c['name']} waiting: {waiting.get('reason', '?')}")
        if last := (c.get("lastState") or {}).get("terminated"):
            notes.append(
                f"{c['name']} last exit: {last.get('reason', '?')} (code {last.get('exitCode')})"
            )
    if app_detail:
        notes.append(f"app: {app_detail}")
    phase = status.get("phase", "Unknown")
    if phase not in ("Pending", "Running", "Succeeded", "Failed"):
        phase = "Unknown"
    return PodStatus(
        name=meta["name"],
        service=service,
        phase=phase,
        ready=ready,
        restarts=sum(int(c.get("restartCount", 0)) for c in containers),
        detail="; ".join(notes) or "no warnings",
    )


class KubernetesBackend:
    def __init__(self, base: Backend, namespace: str, api: KubeAPI) -> None:
        self._base = base
        self._ns = namespace
        self._api = api

    @property
    def services(self) -> tuple[str, ...]:
        return self._base.services

    def _check(self, service: str) -> None:
        if service not in self.services:
            raise UnknownServiceError(
                f"unknown service {service!r}; known: {', '.join(self.services)}"
            )

    async def _pods(self, service: str) -> list[dict[str, Any]]:
        self._check(service)  # before the name goes into a label selector
        data = await self._api.get_json(
            f"/api/v1/namespaces/{self._ns}/pods",
            {"labelSelector": f"{SERVICE_LABEL}={service}"},
        )
        return cast(list[dict[str, Any]], data.get("items", []))

    async def query_metrics(
        self, service: str, metric: MetricName, window_minutes: int
    ) -> MetricSeries:
        return await self._base.query_metrics(service, metric, window_minutes)

    async def list_recent_deploys(self, service: str, hours: int) -> DeployList:
        return await self._base.list_recent_deploys(service, hours)

    async def get_pod_status(self, service: str) -> PodList:
        pods = await self._pods(service)
        try:  # the app's own view (pool usage, config version) is what a human reads next
            app = (await self._base.get_pod_status(service)).pods
            app_detail = app[0].detail if app else ""
        except (httpx.HTTPError, UnknownServiceError):
            app_detail = ""
        return PodList(
            service=service, pods=tuple(pod_status(service, p, app_detail) for p in pods)
        )

    async def search_logs(
        self, service: str, query: str, window_minutes: int, limit: int
    ) -> LogResult:
        hits: list[LogLine] = []
        for pod in (await self._pods(service))[:MAX_PODS]:
            r = await self._api.get(
                f"/api/v1/namespaces/{self._ns}/pods/{pod['metadata']['name']}/log",
                {"sinceSeconds": window_minutes * 60, "timestamps": "true",
                 "tailLines": MAX_LOG_LINES},
            )  # fmt: skip
            for raw in r.text.splitlines():
                line = parse_log_line(raw)
                if line is not None and log_matches(query, line.message):
                    hits.append(line)
        hits.sort(key=lambda x: x.ts)
        return LogResult(
            service=service, query=query, lines=tuple(hits[-limit:]), truncated=len(hits) > limit
        )

    async def get_events(self, service: str, window_minutes: int, limit: int) -> EventList:
        """Events about the service's pods, ReplicaSets and Deployment (names start with the
        service name), newest last."""
        self._check(service)
        data = await self._api.get_json(f"/api/v1/namespaces/{self._ns}/events")
        cutoff = time.time() - window_minutes * 60
        events: list[ClusterEvent] = []
        for e in data.get("items", []):
            obj = e.get("involvedObject", {})
            name = obj.get("name", "")
            ts = parse_ts(_event_time(e))
            if not (name == service or name.startswith(f"{service}-")) or ts is None:
                continue
            if ts < cutoff:
                continue
            events.append(
                ClusterEvent(
                    ts=ts,
                    type="Warning" if e.get("type") == "Warning" else "Normal",
                    reason=e.get("reason", ""),
                    object=f"{obj.get('kind', '?')}/{name}",
                    message=(e.get("message") or "").strip(),
                    count=max(1, int(e.get("count") or 1)),
                )
            )
        events.sort(key=lambda x: x.ts)
        return EventList(
            service=service, events=tuple(events[-limit:]), truncated=len(events) > limit
        )


def _event_time(e: dict[str, Any]) -> str | None:
    t = e.get("lastTimestamp") or e.get("eventTime") or e.get("firstTimestamp")
    return t or (e.get("metadata") or {}).get("creationTimestamp")
