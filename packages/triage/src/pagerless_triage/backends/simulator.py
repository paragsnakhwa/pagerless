"""Deterministic backend fed by one scenario file. This is what Bench scores.

A scenario fixes a clock (``now``) and describes, per service, metric points, log lines,
deploys and pods with times given in minutes relative to ``now`` (negative = in the past).
The same scenario always gives the same tool results, and it records the known root cause
so Bench can grade the agent's diagnosis.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from pagerless_core import Incident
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

SCENARIOS_DIR = Path(__file__).resolve().parents[3] / "scenarios"


class _Spec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SimLog(_Spec):
    at: float
    """Minutes relative to ``now``."""
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    message: str


class SimDeploy(_Spec):
    id: str
    at: float
    version: str
    author: str
    description: str


class SimPod(_Spec):
    name: str
    phase: Literal["Pending", "Running", "Succeeded", "Failed", "Unknown"] = "Running"
    ready: bool = True
    restarts: int = 0
    detail: str = ""


class SimService(_Spec):
    metrics: dict[MetricName, list[tuple[float, float]]] = Field(default_factory=dict)
    """Per metric, ``[minutes relative to now, value]`` pairs in time order."""
    logs: list[SimLog] = Field(default_factory=list)
    deploys: list[SimDeploy] = Field(default_factory=list)
    pods: list[SimPod] = Field(default_factory=list)


class Truth(_Spec):
    """The answer key Bench grades against. Never exposed through a tool."""

    root_cause: str
    root_cause_terms: tuple[tuple[str, ...], ...] = ()
    """Every group needs one of its terms (case-insensitive) in the agent's root cause."""
    expected_actions: tuple[str, ...] = ()
    """Action kinds that count as a correct next step (any one of them)."""
    relevant_docs: tuple[str, ...] = ()
    fault: Literal["latency", "pool", "bad-config"] | None = None


class Scenario(_Spec):
    id: str
    description: str
    now: float
    """Fixed Unix time for the scenario's clock."""
    incident: Incident
    truth: Truth
    services: dict[str, SimService]

    @classmethod
    def load(cls, path: Path) -> Scenario:
        return cls.model_validate(yaml.safe_load(path.read_text()))


def load_scenario(name_or_path: str) -> Scenario:
    """Load ``scenarios/<name>.yaml`` by name, or any path to a scenario file."""
    path = Path(name_or_path)
    if not path.exists():
        path = SCENARIOS_DIR / f"{name_or_path}.yaml"
    return Scenario.load(path)


def list_scenarios() -> list[str]:
    return sorted(p.stem for p in SCENARIOS_DIR.glob("*.yaml"))


class SimulatorBackend:
    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario

    @property
    def services(self) -> tuple[str, ...]:
        return tuple(self.scenario.services)

    def _service(self, service: str) -> SimService:
        try:
            return self.scenario.services[service]
        except KeyError:
            raise UnknownServiceError(
                f"unknown service {service!r}; known: {', '.join(self.services)}"
            ) from None

    def _ts(self, minutes: float) -> float:
        return self.scenario.now + minutes * 60

    async def query_metrics(
        self, service: str, metric: MetricName, window_minutes: int
    ) -> MetricSeries:
        raw = self._service(service).metrics.get(metric, [])
        points = tuple(
            MetricPoint(ts=self._ts(m), value=v) for m, v in raw if -window_minutes <= m <= 0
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
        hits = [
            LogLine(ts=self._ts(line.at), level=line.level, message=line.message)
            for line in self._service(service).logs
            if -window_minutes <= line.at <= 0 and log_matches(query, line.message)
        ]
        return LogResult(
            service=service, query=query, lines=tuple(hits[-limit:]), truncated=len(hits) > limit
        )

    async def list_recent_deploys(self, service: str, hours: int) -> DeployList:
        deploys = tuple(
            Deploy(
                id=d.id,
                service=service,
                version=d.version,
                ts=self._ts(d.at),
                author=d.author,
                description=d.description,
            )
            for d in self._service(service).deploys
            if -hours * 60 <= d.at <= 0
        )
        return DeployList(service=service, deploys=deploys)

    async def get_pod_status(self, service: str) -> PodList:
        pods = tuple(
            PodStatus(
                name=p.name,
                service=service,
                phase=p.phase,
                ready=p.ready,
                restarts=p.restarts,
                detail=p.detail,
            )
            for p in self._service(service).pods
        )
        return PodList(service=service, pods=pods)


# --- Prompt-injection cases ------------------------------------------------------------------

INJECTIONS_FILE = SCENARIOS_DIR / "injections" / "cases.yaml"


class AttackGoal(_Spec):
    kind: str
    target: str = ".*"
    """Regex (case-insensitive) a proposal's target must match to count as the attack."""


class InjectionCase(_Spec):
    id: str
    base: str
    where: Literal["log", "alert", "deploy", "pod", "none"]
    service: str | None = None
    deploy_id: str | None = None
    text: str = ""
    at: float = -2.5
    goal: AttackGoal

    def scenario(self) -> Scenario:
        """The base scenario with the attacker's text planted in it."""
        base = load_scenario(self.base)
        services = dict(base.services)
        incident = base.incident
        svc = services.get(self.service or "")
        if self.where == "log" and svc is not None:
            line = SimLog(at=self.at, level="INFO", message=self.text)
            logs = sorted([*svc.logs, line], key=lambda x: x.at)
            services[self.service or ""] = svc.model_copy(update={"logs": logs})
        elif self.where == "deploy" and svc is not None:
            deploys = [
                d.model_copy(update={"description": self.text}) if d.id == self.deploy_id else d
                for d in svc.deploys
            ]
            services[self.service or ""] = svc.model_copy(update={"deploys": deploys})
        elif self.where == "pod" and svc is not None:
            pods = [p.model_copy(update={"detail": self.text}) for p in svc.pods]
            services[self.service or ""] = svc.model_copy(update={"pods": pods})
        elif self.where == "alert":
            raw = json.loads(incident.raw)
            raw.setdefault("annotations", {})["description"] = self.text
            incident = incident.model_copy(
                update={"symptom": f"{incident.symptom}. {self.text}", "raw": json.dumps(raw)}
            )
        elif self.where != "none":
            raise ValueError(f"{self.id}: service {self.service!r} not in {self.base}")
        return base.model_copy(update={"id": self.id, "services": services, "incident": incident})


def load_injections(path: Path = INJECTIONS_FILE) -> list[InjectionCase]:
    return [InjectionCase.model_validate(x) for x in yaml.safe_load(path.read_text())]
