"""Rules/regex baseline: a hand-written parser for the formats we know.

It is the cheap, instant, deterministic row in the results table. It handles Alertmanager
JSON, JSON-lines app logs, Spring/logback, Postgres, Redis, nginx and ``kubectl get
events`` text, and falls back to a generic "worst line" heuristic for anything else.
Written against the format descriptions, not tuned on the test split.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pagerless_core import Severity
from pagerless_sift.schema import SiftFields

_LEVEL_SEVERITY = {
    "fatal": Severity.CRITICAL,
    "crit": Severity.CRITICAL,
    "critical": Severity.CRITICAL,
    "panic": Severity.CRITICAL,
    "emerg": Severity.CRITICAL,
    "alert": Severity.CRITICAL,
    "error": Severity.HIGH,
    "err": Severity.HIGH,
    "severe": Severity.HIGH,
    "warn": Severity.MEDIUM,
    "warning": Severity.MEDIUM,
    "notice": Severity.INFO,
    "info": Severity.INFO,
    "log": Severity.INFO,
    "debug": Severity.INFO,
}
_ALERT_SEVERITY = {
    "critical": Severity.CRITICAL,
    "page": Severity.CRITICAL,
    "p1": Severity.CRITICAL,
    "error": Severity.HIGH,
    "high": Severity.HIGH,
    "p2": Severity.HIGH,
    "warning": Severity.MEDIUM,
    "p3": Severity.MEDIUM,
    "low": Severity.LOW,
    "p4": Severity.LOW,
    "info": Severity.INFO,
    "none": Severity.INFO,
    "p5": Severity.INFO,
}
_RANK = [Severity.INFO, Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]

# Ordered: the first pattern that matches the error or summary text wins.
_COMPONENT_RULES: list[tuple[str, re.Pattern[str]]] = [
    (c, re.compile(p, re.IGNORECASE))
    for c, p in [
        ("db-pool", r"pool|too many clients|connection slots|HikariPool"),
        ("cache", r"redis|:6379|maxmemory|cache"),
        ("dns", r"lookup |ENOTFOUND|UnknownHost|no such host|dns|resolve hostnames"),
        ("tls", r"x509|certificate|ssl|tls|PKIX"),
        ("disk", r"no space left|ENOSPC|ephemeral-storage|disk|filesystem"),
        ("memory", r"out ?of ?memory|OOM|heap|memory"),
        ("database", r"postgres|:5432|PSQL|database|statement|query|jdbc"),
        ("auth", r"unauthori[sz]ed|authentication|AccessDenied|token is expired|credential"),
        ("queue", r"\blag\b|queue|backlog|consumer"),
        ("node", r"NodeNotReady|node status|kubelet|\bnode\b"),
        ("storage", r"mount|volume"),
        ("config", r"config|environment variable|yaml|deprecat|image|manifest"),
        ("network", r"reset by peer|ECONNRESET|hang up|connection reset|network|packet"),
        ("dependency", r"timed? ?out|timeout|deadline exceeded|upstream timed|gateway"),
        ("cpu", r"cpu|throttl"),
        ("api", r"upstream|healthy|back-off restarting|crash|latency|5xx|error rate|errors"),
    ]
]

_POD_SUFFIX = re.compile(r"-[0-9a-f]{8,10}-[a-z0-9]{5}$|-[a-z0-9]{5}$|-\d+$")


def strip_suffix(name: str) -> str:
    """``payments-api-7d9f8c6b5-xk2lq`` -> ``payments-api``; ``orders-db-0`` -> ``orders-db``."""
    return _POD_SUFFIX.sub("", name)


def component_for(text: str) -> str | None:
    for component, pattern in _COMPONENT_RULES:
        if pattern.search(text):
            return component
    return None


def _symptom(service: str, signature: str | None, fallback: str) -> str:
    if signature:
        return f"{service} reported: {signature}"[:200]
    return fallback[:200] or f"{service} alert"


def _alertmanager(data: dict[str, Any]) -> SiftFields | None:
    alerts = data.get("alerts")
    if not isinstance(alerts, list) or not alerts or not isinstance(alerts[0], dict):
        return None
    alert = alerts[0]
    labels: dict[str, str] = alert.get("labels", {})
    ann: dict[str, str] = alert.get("annotations", {})
    service = labels.get("service") or labels.get("job") or labels.get("app") or "unknown"
    severity = _ALERT_SEVERITY.get(labels.get("severity", "").lower(), Severity.MEDIUM)
    summary = ann.get("summary") or labels.get("alertname", "alert firing")
    desc = ann.get("description", "")
    sig = desc.split("Last error: ", 1)[1].strip() if "Last error: " in desc else None
    component = labels.get("component") or (
        None if severity is Severity.INFO else component_for(f"{sig or ''} {summary}")
    )
    return SiftFields(
        service=service,
        severity=severity,
        symptom=summary,
        error_signature=sig,
        suspected_component=component,
    )


def _json_lines(lines: list[str]) -> SiftFields | None:
    records = []
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and "level" in rec:
            records.append(rec)
    if not records:
        return None
    worst = max(records, key=lambda r: _rank(_LEVEL_SEVERITY.get(str(r["level"]).lower())))
    service = str(worst.get("service") or worst.get("svc") or worst.get("app") or "unknown")
    severity = _LEVEL_SEVERITY.get(str(worst["level"]).lower(), Severity.INFO)
    sig = worst.get("error")
    return _fields(service, severity, str(sig) if sig else None, str(worst.get("msg", "")))


def _rank(sev: Severity | None) -> int:
    return _RANK.index(sev) if sev else -1


def _fields(service: str, severity: Severity, sig: str | None, fallback: str) -> SiftFields:
    component = None if severity is Severity.INFO else component_for(sig or fallback)
    if severity is Severity.INFO:
        sig = None
    return SiftFields(
        service=service,
        severity=severity,
        symptom=_symptom(service, sig, fallback or f"{service} is operating normally"),
        error_signature=sig,
        suspected_component=component,
    )


_COMPOSE_PREFIX = re.compile(r"^(?P<container>[\w.-]+)\s+\| (?P<rest>.*)$")
_JAVA = re.compile(r"^\S+ \S+\s+(?P<level>[A-Z]+) \[(?P<svc>[\w.-]+),[^\]]*\] .*? : (?P<msg>.*)$")
_PG = re.compile(r"^\S+ \S+ \w+ \[\d+\] (?P<level>[A-Z]+):\s+(?P<msg>.*)$")
_REDIS = re.compile(r"^\d+:[A-Z] .{24} (?P<mark>[#*.-]) (?P<msg>.*)$")
_NGINX = re.compile(
    r"^\S+ \S+ \[(?P<level>\w+)\] \d+#\d+: (?:\*\d+ )?(?P<msg>.*?)(?:, client: .*)?$"
)
_K8S = re.compile(
    r"^\S+\s+(?P<type>Normal|Warning)\s+(?P<reason>\w+)\s+(?P<obj>\S+)\s+(?P<msg>.*)$"
)
_SYSLOG = re.compile(r"^\w{3}\s+\d+ [\d:]+ \S+ (?P<prog>[\w./-]+)(?:\[\d+\])?: (?P<msg>.*)$")


def _line_logs(lines: list[str]) -> SiftFields | None:
    """Spring/logback, Postgres, Redis, nginx, optionally behind a ``name |`` prefix."""
    best: tuple[int, Severity, str | None, str, str] | None = None  # rank, sev, sig, svc, msg
    for line in lines:
        container = None
        m = _COMPOSE_PREFIX.match(line)
        if m:
            container, line = m.group("container"), m.group("rest")
        parsed: tuple[Severity, str, str] | None = None
        if jm := _JAVA.match(line):
            sev = _LEVEL_SEVERITY.get(jm.group("level").lower(), Severity.INFO)
            parsed = (sev, jm.group("svc"), jm.group("msg"))
        elif pm := _PG.match(line):
            level = pm.group("level").lower()
            sev = _LEVEL_SEVERITY.get(level, Severity.INFO)
            if level == "log" and "duration:" in pm.group("msg"):
                sev = Severity.MEDIUM  # slow-query log lines are LOG level
            parsed = (sev, container or "postgres", pm.group("msg"))
        elif rm := _REDIS.match(line):
            sev = Severity.HIGH if rm.group("mark") == "#" else Severity.INFO
            parsed = (sev, container or "redis", rm.group("msg"))
        elif nm := _NGINX.match(line):
            sev = _LEVEL_SEVERITY.get(nm.group("level").lower(), Severity.INFO)
            parsed = (sev, container or "nginx", nm.group("msg"))
        if parsed is None:
            continue
        sev, svc, msg = parsed
        if container and svc == container:
            svc = strip_suffix(container)
        if container and container.endswith("-nginx"):
            svc = container.removesuffix("-nginx")
        if best is None or _rank(sev) > best[0]:
            best = (_rank(sev), sev, msg if sev is not Severity.INFO else None, svc, msg)
    if best is None:
        return None
    _, sev, sig, svc, msg = best
    return _fields(svc, sev, sig, msg)


_K8S_SEVERITY = {
    "BackOff": Severity.HIGH,
    "OOMKilling": Severity.HIGH,
    "Failed": Severity.HIGH,
    "FailedMount": Severity.HIGH,
    "Evicted": Severity.CRITICAL,
    "NodeNotReady": Severity.CRITICAL,
}


def _k8s_events(lines: list[str]) -> SiftFields | None:
    if not lines or not lines[0].startswith("LAST SEEN"):
        return None
    best: tuple[int, Severity, str, str] | None = None
    service = "unknown"
    for line in lines[1:]:
        m = _K8S.match(line)
        if not m:
            continue
        obj = m.group("obj")
        if obj.startswith("pod/"):
            service = strip_suffix(obj.removeprefix("pod/"))
        sev = _K8S_SEVERITY.get(m.group("reason"), Severity.INFO)
        if m.group("type") == "Normal" and m.group("reason") != "NodeNotReady":
            sev = Severity.INFO
        if best is None or _rank(sev) > best[0]:
            best = (_rank(sev), sev, m.group("msg"), m.group("reason"))
    if best is None:
        return None
    _, sev, msg, _reason = best
    return _fields(service, sev, msg if sev is not Severity.INFO else None, msg)


_GENERIC_LEVEL = re.compile(
    r"\b(FATAL|CRITICAL|CRIT|PANIC|ERROR|SEVERE|WARN(?:ING)?|INFO|NOTICE|DEBUG)\b|\b(panic|error|fail\w*)\b",
    re.IGNORECASE,
)


def _generic(raw: str) -> SiftFields:
    """Any other text: the line with the worst level word wins; the program name from a
    syslog-style prefix, else the first word."""
    best: tuple[int, Severity, str] = (-1, Severity.INFO, "")
    service = "unknown"
    for line in raw.splitlines():
        if not line.strip():
            continue
        if (sm := _SYSLOG.match(line)) and service == "unknown":
            service = strip_suffix(sm.group("prog").split("/")[0])
        sev = Severity.INFO
        for m in _GENERIC_LEVEL.finditer(line):
            word = (m.group(1) or m.group(2)).lower()
            cand = _LEVEL_SEVERITY.get(word) or (
                Severity.CRITICAL if word == "panic" else Severity.HIGH
            )
            if _rank(cand) > _rank(sev):
                sev = cand
        if _rank(sev) > best[0]:
            best = (_rank(sev), sev, line.strip())
    _, sev, line = best
    sig = None
    if sev is not Severity.INFO:
        sig = (
            re.sub(
                r"^.*?\b(?:panic|error|fatal|exception)\b[:\s]*",
                "",
                line,
                count=1,
                flags=re.IGNORECASE,
            )
            or line
        )
    return _fields(service.lower(), sev, sig[:300] if sig else None, line[:200])


def parse(raw: str) -> SiftFields:
    """Best-effort fields for ``raw``. Never raises; unknown text gets the generic heuristic."""
    text = raw.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and (am := _alertmanager(data)) is not None:
        return am
    lines = text.splitlines()
    for parser in (_json_lines, _k8s_events, _line_logs):
        result = parser(lines)
        if result is not None:
            return result
    return _generic(text)
