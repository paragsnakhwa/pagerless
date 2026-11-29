"""RoutedModelClient: logical name -> model id -> provider, chosen by config."""

from __future__ import annotations

import pytest

from pagerless_core import ChatMessage, Completion, ModelClient, Role
from pagerless_core.routing import (
    Provider,
    RoutedModelClient,
    default_client,
    default_provider,
    missing_credentials,
    provider_for,
)

KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (*KEYS, "PAGERLESS_PROVIDER", "PAGERLESS_MODEL_JUDGE"):
        monkeypatch.delenv(k, raising=False)


class FakeProvider:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[str] = []

    def complete_model(
        self,
        messages: list[ChatMessage],
        *,
        model_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        self.calls.append(model_id)
        return Completion(
            text=self.name, model=model_id, input_tokens=1, output_tokens=1, latency_ms=0
        )


def test_dispatches_by_model_prefix_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    fakes: dict[Provider, FakeProvider] = {}

    def factory(p: Provider) -> FakeProvider:
        return fakes.setdefault(p, FakeProvider(p))

    client = RoutedModelClient(
        {"copilot-answer": "gemini-3.1-flash-lite", "judge": "gemini-3.5-flash"}, factory
    )
    assert isinstance(client, ModelClient)
    msg = [ChatMessage(role=Role.USER, content="q")]
    assert client.complete(msg, model="copilot-answer").text == "gemini"

    monkeypatch.setenv("PAGERLESS_MODEL_JUDGE", "claude-opus-5-5")
    out = client.complete(msg, model="judge")
    assert out.text == "anthropic" and out.model == "claude-opus-5-5"
    assert fakes["gemini"].calls == ["gemini-3.1-flash-lite"]


def test_provider_for_rejects_unknown_ids() -> None:
    assert provider_for("claude-haiku-5-5") == "anthropic"
    assert provider_for("gemini-3.5-flash") == "gemini"
    assert provider_for("gemma-4-31b-it") == "gemini"
    with pytest.raises(ValueError):
        provider_for("llama-3")


def test_default_provider_follows_keys_then_explicit_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert default_provider() is None and default_client() is None
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert default_provider() == "gemini"
    client = default_client()
    assert client is not None and client.route("judge") == "gemini-3.5-flash"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert default_provider() == "anthropic"
    monkeypatch.setenv("PAGERLESS_PROVIDER", "gemini")
    assert default_provider() == "gemini"
    monkeypatch.setenv("PAGERLESS_PROVIDER", "openai")
    with pytest.raises(ValueError):
        default_provider()


def test_missing_credentials_names_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("PAGERLESS_MODEL_JUDGE", "claude-opus-5-5")
    client = RoutedModelClient({"copilot-answer": "gemini-3.1-flash-lite", "judge": "x"})
    assert missing_credentials(client, ["copilot-answer", "judge"]) == [
        "judge -> claude-opus-5-5 needs ANTHROPIC_API_KEY"
    ]


def test_gateway_url_selects_the_gateway_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from pagerless_core.gateway_client import GatewayModelClient

    monkeypatch.setenv("PAGERLESS_GATEWAY_URL", "http://localhost:8090")
    client = default_client()  # no provider key needed
    assert isinstance(client, GatewayModelClient)
    assert client.route("copilot-answer") == "copilot-answer"
    assert missing_credentials(client, ["copilot-answer", "judge"]) == []
