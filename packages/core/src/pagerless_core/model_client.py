"""The one interface every service uses to call a model.

Until the Gateway exists, implementations call providers directly. Afterwards a single
OpenAI-compatible implementation points at the Gateway, and services ask for a logical
model name (``sift``, ``triage-planner``, ``copilot-answer``, ``judge``) instead of a
provider model id. Swapping models is then a config change, not a code change.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class ChatMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Role
    content: str


class Completion(BaseModel):
    """A model response plus the numbers Bench and telemetry need."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    model: str
    """The concrete model that served the request (after any Gateway routing)."""
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: float = Field(ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    cached: bool = False


@runtime_checkable
class ModelClient(Protocol):
    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion: ...
