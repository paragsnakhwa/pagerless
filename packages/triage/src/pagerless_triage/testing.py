"""Test helpers: a scripted model that returns agent steps in order, no network."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from pagerless_core import ChatMessage, Completion


class ScriptedModel:
    """Returns the given replies in order and records the messages it was sent."""

    def __init__(self, replies: Sequence[dict[str, Any] | str]) -> None:
        self._replies = list(replies)
        self.calls: list[list[ChatMessage]] = []

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        self.calls.append(messages)
        r = self._replies.pop(0) if self._replies else {"action": "call_tool", "tool": "x"}
        return Completion(
            text=r if isinstance(r, str) else json.dumps(r),
            model="scripted",
            input_tokens=100,
            output_tokens=20,
            latency_ms=1.0,
            cost_usd=0.001,
        )


def tool(name: str, **args: Any) -> dict[str, Any]:
    return {"action": "call_tool", "tool": name, "args": args}


def finish(
    proposals: list[dict[str, Any]],
    root_cause: str = "reconcile-orders holds every db connection",
    citations: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "action": "finish",
        "root_cause": root_cause,
        "confidence": 0.8,
        "evidence": ["pool 10/10 in use"],
        "citations": list(citations),
        "proposals": proposals,
    }
