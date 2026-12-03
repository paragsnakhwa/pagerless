"""The read-only interface every infra backend implements.

There are no write methods on purpose: the MCP server can only expose what a backend
offers, so "no write tools" holds by construction rather than by a prompt.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pagerless_triage.models import (
    DeployList,
    EventList,
    LogResult,
    MetricName,
    MetricSeries,
    PodList,
)


class UnknownServiceError(ValueError):
    """The service isn't one this backend knows. Returned to the agent as a tool error."""


class Backend(Protocol):
    @property
    def services(self) -> tuple[str, ...]: ...

    async def query_metrics(
        self, service: str, metric: MetricName, window_minutes: int
    ) -> MetricSeries: ...

    async def search_logs(
        self, service: str, query: str, window_minutes: int, limit: int
    ) -> LogResult: ...

    async def list_recent_deploys(self, service: str, hours: int) -> DeployList: ...

    async def get_pod_status(self, service: str) -> PodList: ...


@runtime_checkable
class EventBackend(Backend, Protocol):
    """A backend that can also list cluster events (only the Kubernetes one). The MCP server
    registers ``get_events`` only for these, so simulator runs keep their five tools."""

    async def get_events(self, service: str, window_minutes: int, limit: int) -> EventList: ...


def log_matches(query: str, message: str) -> bool:
    """Case-insensitive: a line matches if it contains any whitespace-separated query term.

    An empty query matches everything. Both backends use this so they agree on results.
    """
    terms = query.lower().split()
    if not terms:
        return True
    text = message.lower()
    return any(t in text for t in terms)


def summarize(values: list[float]) -> tuple[float | None, float | None]:
    """(latest, max) of a series, or (None, None) if it is empty."""
    return (values[-1], max(values)) if values else (None, None)
