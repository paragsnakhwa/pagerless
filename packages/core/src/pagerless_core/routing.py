"""Route logical model names to a provider by config, not code.

A route table maps logical names (``copilot-answer``, ``judge``) to concrete model ids,
and the id's prefix picks the provider: ``claude-*`` goes to Anthropic, ``gemini-*`` to
Google. So ``PAGERLESS_MODEL_JUDGE=claude-opus-5-5`` with a Gemini answerer is one env
var. This is the in-process version of the Gateway's route table; when the Gateway lands,
the table moves there and services keep the same logical names.

Which default table applies:
  PAGERLESS_PROVIDER=anthropic|gemini   explicit choice
  otherwise                             Anthropic if ANTHROPIC_API_KEY is set, else Gemini
                                        if GEMINI_API_KEY is set
Per-route overrides (``PAGERLESS_MODEL_<NAME>``) win over either table.
Setting ``PAGERLESS_GATEWAY_URL`` bypasses all of this: ``default_client()`` returns a
``GatewayModelClient`` and the Gateway's own route table applies.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Literal, Protocol

from pagerless_core import anthropic_client, gemini_client
from pagerless_core.gateway_client import GatewayModelClient, gateway_url
from pagerless_core.model_client import ChatMessage, Completion, resolve_route

Provider = Literal["anthropic", "gemini"]
PROVIDERS: tuple[Provider, ...] = ("anthropic", "gemini")


class ProviderClient(Protocol):
    def complete_model(
        self,
        messages: list[ChatMessage],
        *,
        model_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion: ...


def provider_for(model_id: str) -> Provider:
    if model_id.startswith("claude-"):
        return "anthropic"
    if model_id.startswith(("gemini-", "gemma-")):  # Google serves open Gemma models too
        return "gemini"
    raise ValueError(
        f"no provider for model id {model_id!r} (expected claude-*, gemini-* or gemma-*)"
    )


def has_credentials(provider: Provider) -> bool:
    if provider == "anthropic":
        return anthropic_client.has_credentials()
    return gemini_client.has_credentials()


def default_provider() -> Provider | None:
    """The provider whose default routes apply, or None when no key is configured."""
    chosen = os.environ.get("PAGERLESS_PROVIDER")
    for p in PROVIDERS:
        if chosen == p:
            return p
    if chosen:
        raise ValueError(f"PAGERLESS_PROVIDER must be anthropic or gemini, not {chosen!r}")
    for p in PROVIDERS:
        if has_credentials(p):
            return p
    return None


def default_routes(provider: Provider) -> Mapping[str, str]:
    if provider == "anthropic":
        return anthropic_client.DEFAULT_ROUTES
    return gemini_client.DEFAULT_ROUTES


def _make(provider: Provider) -> ProviderClient:
    if provider == "anthropic":
        return anthropic_client.AnthropicModelClient()
    return gemini_client.GeminiModelClient()


class RoutedModelClient:
    """A ``ModelClient`` that dispatches each logical name to the provider that serves it."""

    def __init__(
        self,
        routes: Mapping[str, str],
        factory: Callable[[Provider], ProviderClient] = _make,
    ) -> None:
        self._routes = routes
        self._factory = factory
        self._clients: dict[Provider, ProviderClient] = {}

    def route(self, logical: str) -> str:
        return resolve_route(logical, self._routes)

    def provider_client(self, provider: Provider) -> ProviderClient:
        if provider not in self._clients:
            self._clients[provider] = self._factory(provider)
        return self._clients[provider]

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        model_id = self.route(model)
        return self.provider_client(provider_for(model_id)).complete_model(
            messages, model_id=model_id, max_tokens=max_tokens, temperature=temperature
        )


def missing_credentials(
    client: RoutedModelClient | GatewayModelClient, logical_names: list[str]
) -> list[str]:
    """Human-readable problems, e.g. a route to Claude with no Anthropic key. Empty if OK.

    Through the Gateway the provider keys live in the Gateway, not here."""
    if isinstance(client, GatewayModelClient):
        return []
    problems = []
    for name in logical_names:
        model_id = client.route(name)
        provider = provider_for(model_id)
        if not has_credentials(provider):
            key = "ANTHROPIC_API_KEY" if provider == "anthropic" else "GEMINI_API_KEY"
            problems.append(f"{name} -> {model_id} needs {key}")
    return problems


def default_client() -> RoutedModelClient | GatewayModelClient | None:
    """The Gateway client when ``PAGERLESS_GATEWAY_URL`` is set; otherwise a routed client
    over the default table, or None when no provider key is set."""
    if gateway_url():
        return GatewayModelClient()
    provider = default_provider()
    if provider is None:
        return None
    return RoutedModelClient(default_routes(provider))
