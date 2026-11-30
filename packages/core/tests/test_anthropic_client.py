"""AnthropicModelClient without network: a stub stands in for the SDK client."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from pagerless_core import ChatMessage, Role
from pagerless_core.anthropic_client import (
    AnthropicModelClient,
    ModelRefusedError,
    cost_usd,
    has_credentials,
    resolve_route,
)


class StubMessages:
    def __init__(self, stop_reason: str = "end_turn") -> None:
        self.kwargs: dict[str, Any] = {}
        self.stop_reason = stop_reason

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        return SimpleNamespace(
            model=kwargs["model"],
            stop_reason=self.stop_reason,
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text="hello"),
            ],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=500),
        )


def _client(messages: StubMessages) -> AnthropicModelClient:
    stub = SimpleNamespace(beta=SimpleNamespace(messages=messages))
    return AnthropicModelClient(client=stub)  # type: ignore[arg-type]


def test_routes_logical_name_and_reports_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAGERLESS_MODEL_JUDGE", raising=False)
    msgs = StubMessages()
    out = _client(msgs).complete(
        [
            ChatMessage(role=Role.SYSTEM, content="be strict"),
            ChatMessage(role=Role.USER, content="grade this"),
        ],
        model="judge",
    )
    assert msgs.kwargs["model"] == "claude-opus-5-5"
    assert msgs.kwargs["system"] == "be strict"
    assert msgs.kwargs["messages"] == [{"role": "user", "content": "grade this"}]
    assert "temperature" not in msgs.kwargs
    assert out.text == "hello" and out.model == "claude-opus-5-5"
    assert out.cost_usd == pytest.approx((1000 * 4 + 500 * 20) / 1e6)


def test_env_overrides_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAGERLESS_MODEL_COPILOT_ANSWER", "claude-haiku-5-5")
    assert resolve_route("copilot-answer") == "claude-haiku-5-5"
    with pytest.raises(KeyError):
        resolve_route("no-such-route")


def test_refusal_raises() -> None:
    with pytest.raises(ModelRefusedError):
        _client(StubMessages(stop_reason="refusal")).complete(
            [ChatMessage(role=Role.USER, content="x")], model="judge"
        )


def test_unknown_price_is_none_and_credentials_check(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cost_usd("some-local-model", 10, 10) is None
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert not has_credentials()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert has_credentials()
