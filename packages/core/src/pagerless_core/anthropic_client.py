"""A ``ModelClient`` backed by the Anthropic Messages API.

Services still ask for logical model names (``copilot-answer``, ``judge``); a route table
maps them to concrete model ids. Once the Gateway exists it replaces this client, and the
route table moves there.

Configuration (environment):
  ANTHROPIC_API_KEY             credentials (or any other source the SDK resolves)
  PAGERLESS_MODEL_<NAME>        override a route, e.g. PAGERLESS_MODEL_JUDGE=claude-sonnet-5-5
                                (dashes in the logical name become underscores)
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from typing import Literal

import anthropic
from anthropic.types.beta import BetaMessageParam, BetaOutputConfigParam

from pagerless_core.model_client import ChatMessage, Completion, ModelRefusedError, Role
from pagerless_core.model_client import resolve_route as _resolve_route

DEFAULT_ROUTES: Mapping[str, str] = {
    "copilot-answer": "claude-opus-5-5",
    "judge": "claude-opus-5-5",
    "triage-planner": "claude-opus-5-5",
}

# USD per million tokens (input, output), Anthropic first-party list prices on 2026-11-30.
PRICES_PER_MTOK: Mapping[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-opus-4-8": (5.00, 25.00),
}

# Server-side fallback when the requested model declines a request: the API re-runs it on
# a substitute model inside the same call. The served model is reported in Completion.model.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def has_credentials() -> bool:
    """True if an API key is configured. Callers use this to skip model-based evals cleanly."""
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def resolve_route(logical: str, routes: Mapping[str, str] = DEFAULT_ROUTES) -> str:
    return _resolve_route(logical, routes)


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    price = PRICES_PER_MTOK.get(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000


class AnthropicModelClient:
    def __init__(
        self,
        client: anthropic.Anthropic | None = None,
        routes: Mapping[str, str] = DEFAULT_ROUTES,
        effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium",
    ) -> None:
        self._client = client or anthropic.Anthropic()
        self._routes = routes
        self._effort = effort

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        """Call the model behind logical name ``model``."""
        return self.complete_model(
            messages, model_id=resolve_route(model, self._routes), max_tokens=max_tokens
        )

    def complete_model(
        self,
        messages: list[ChatMessage],
        *,
        model_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        """Call a concrete Claude model id (routing already done, e.g. by ``RoutedModelClient``).

        ``temperature`` is accepted for the protocol but not sent: current Claude models
        reject sampling parameters. Thinking is adaptive and always on; ``effort`` sets depth,
        and thinking tokens are billed as output tokens.
        """
        system = "\n\n".join(m.content for m in messages if m.role is Role.SYSTEM)
        turns: list[BetaMessageParam] = []
        for m in messages:
            if m.role is Role.USER:
                turns.append({"role": "user", "content": m.content})
            elif m.role is Role.ASSISTANT:
                turns.append({"role": "assistant", "content": m.content})
        output_config: BetaOutputConfigParam = {"effort": self._effort}
        t0 = time.perf_counter()
        response = self._client.beta.messages.create(
            model=model_id,
            max_tokens=max_tokens,
            system=system or anthropic.omit,
            messages=turns,
            output_config=output_config,
            betas=[_FALLBACK_BETA],
            fallbacks="default",
        )
        latency_ms = (time.perf_counter() - t0) * 1000
        if response.stop_reason == "refusal":
            raise ModelRefusedError(f"{response.model} declined the request")
        text = "".join(b.text for b in response.content if b.type == "text")
        usage = response.usage
        return Completion(
            text=text,
            model=response.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            latency_ms=latency_ms,
            cost_usd=cost_usd(response.model, usage.input_tokens, usage.output_tokens),
        )
