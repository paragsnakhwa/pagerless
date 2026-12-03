"""Alert text → ``Incident``: Sift when it works, the raw path when it doesn't.

Sift (the fine-tuned 1.5B model, logical name ``sift``, served through the Gateway) reads the
raw alert and fills the structured fields. If Sift is off, down, slow, or replies with
something that isn't a valid record, the caller's ``fallback`` incident is used instead: for
an Alertmanager alert that is today's label mapping, and the raw text always goes to the
agent as well. A failure never triggers a second, paid conversion call.

Sift is a converter, not an injection filter: it can copy instruction-like text from an
alert into ``symptom``. The agent treats its fields as untrusted, like the raw alert.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from pagerless_core import Incident, ModelClient, Severity
from pagerless_core.tracing import SpanKind, span
from pagerless_sift.client import convert


class Intake(BaseModel):
    """How the incident's fields were made."""

    source: Literal["sift", "raw"]
    skipped: Literal["off", "unavailable", "invalid"] | None = None
    """Why Sift's fields weren't used (``None`` when they were)."""
    sift_ms: float | None = None
    served_by: str = ""
    detail: str = ""


def unparsed_incident(raw: str) -> Incident:
    """The fallback for text with no labels to map (raw log lines): only the raw text."""
    return Incident(
        service="unknown",
        severity=Severity.MEDIUM,
        symptom="unparsed alert; read the raw text",
        raw=raw,
    )


def to_incident(raw: str, fallback: Incident, sift: ModelClient | None) -> tuple[Incident, Intake]:
    """Sift's incident for ``raw``, or ``fallback`` and the reason Sift was skipped."""
    if sift is None:
        return fallback, Intake(source="raw", skipped="off")
    with span("sift.parse", SpanKind.LLM, {"gen_ai.request.model": "sift"}) as sp:
        conv = convert(raw, sift)
        sp.set_attribute("pagerless.sift.status", conv.status)
        sp.set_attribute("pagerless.sift.ms", round(conv.latency_ms, 1))
        if conv.detail:
            sp.set_attribute("pagerless.sift.detail", conv.detail)
    incident = conv.incident(raw)
    ms = round(conv.latency_ms, 1)
    if incident is not None:
        return incident, Intake(source="sift", sift_ms=ms, served_by=conv.served_by)
    assert conv.status != "ok"
    return fallback, Intake(
        source="raw", skipped=conv.status, sift_ms=ms, served_by=conv.served_by, detail=conv.detail
    )


def sift_client() -> ModelClient | None:
    """The Gateway's ``sift`` route when ``PAGERLESS_GATEWAY_URL`` is set, else None (Sift off).

    Sift runs only through the Gateway, which owns the local model's address and timeout; with
    no Gateway there is no local model to call, and Triage reads the raw alert as before."""
    from pagerless_core.gateway_client import GatewayModelClient, gateway_url

    return GatewayModelClient() if gateway_url() else None
