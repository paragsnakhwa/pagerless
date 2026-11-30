"""Pick the backend chain for a request.

Two ways to choose, both by config:
- by **task**: the client names a logical model (``copilot-answer``) and the route table
  gives its chain.
- by **complexity**: the client asks for ``auto`` and a size heuristic picks the ``cheap`` or
  ``frontier`` chain. Long prompts and long conversations (agent loops) go to the frontier.

The heuristic is deliberately simple. It saves money only if cheap-chain answers are good
enough for the short prompts; that quality is not measured yet (Bench would score it).
"""

from __future__ import annotations

from dataclasses import dataclass

from pagerless_core import ChatMessage
from pagerless_gateway.config import GatewayConfig
from pagerless_gateway.tokens import estimate_tokens

AUTO = "auto"


@dataclass(frozen=True)
class Route:
    logical: str
    chain: list[str]
    decision: str
    """Why this chain: ``route-table`` or ``auto:cheap`` / ``auto:frontier (reason)``."""


def prompt_tokens(messages: list[ChatMessage]) -> int:
    return sum(estimate_tokens(m.content) for m in messages)


def resolve(config: GatewayConfig, model: str, messages: list[ChatMessage]) -> Route:
    if model != AUTO:
        chain = config.routes.get(model)
        if chain is None:
            raise KeyError(f"unknown model {model!r}")
        return Route(model, chain, "route-table")
    tokens = prompt_tokens(messages)
    if tokens >= config.auto.complex_input_tokens:
        return Route(model, config.routes["frontier"], f"auto:frontier (prompt ~{tokens} tokens)")
    if len(messages) >= config.auto.complex_turns:
        return Route(model, config.routes["frontier"], f"auto:frontier ({len(messages)} turns)")
    return Route(model, config.routes["cheap"], "auto:cheap")
