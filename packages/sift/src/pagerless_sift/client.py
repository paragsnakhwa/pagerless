"""Run Sift on one alert through a ``ModelClient`` and say what happened.

Callers (the Triage webhook, Bench) treat anything but ``ok`` as "skip Sift": they hand the
raw alert to the next step instead of paying for a second conversion call elsewhere.

- ``ok``: the reply is one JSON object that fits ``SiftFields``.
- ``unavailable``: the call failed (server down, timeout, the Gateway has no ``sift`` backend).
- ``invalid``: the model answered, but not with a valid record (bad JSON, wrong field, cut off).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Literal

from pagerless_core import ChatMessage, Incident, ModelClient, Role
from pagerless_sift.schema import SYSTEM_PROMPT, SiftFields, parse_reply, user_prompt

Status = Literal["ok", "unavailable", "invalid"]

MAX_TOKENS = 384
"""Same limit as the benchmark, so the measured invalid rate carries over."""


@dataclass(frozen=True)
class Conversion:
    status: Status
    fields: SiftFields | None
    latency_ms: float
    served_by: str = ""
    detail: str = ""
    """The error for ``unavailable``, the start of the reply for ``invalid``."""

    def incident(self, raw: str) -> Incident | None:
        return self.fields.to_incident(raw) if self.fields is not None else None


def messages(raw: str) -> list[ChatMessage]:
    return [
        ChatMessage(role=Role.SYSTEM, content=SYSTEM_PROMPT),
        ChatMessage(role=Role.USER, content=user_prompt(raw)),
    ]


def convert(raw: str, model: ModelClient, *, logical: str = "sift") -> Conversion:
    """One Sift call. Never raises for a model or network failure; see ``Conversion.status``."""
    t0 = time.perf_counter()
    try:
        c = model.complete(messages(raw), model=logical, max_tokens=MAX_TOKENS, temperature=0.0)
    except Exception as e:  # any failure means "no structured fields", never a crash
        ms = (time.perf_counter() - t0) * 1000
        return Conversion("unavailable", None, ms, detail=f"{type(e).__name__}: {e}"[:300])
    ms = (time.perf_counter() - t0) * 1000
    fields = parse_reply(c.text)
    if fields is None:
        return Conversion("invalid", None, ms, c.model, detail=c.text[:300])
    return Conversion("ok", fields, ms, c.model)
