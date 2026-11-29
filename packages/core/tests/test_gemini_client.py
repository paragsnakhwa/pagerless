"""GeminiModelClient without network: httpx.MockTransport stands in for the API."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from pagerless_core import ChatMessage, Role
from pagerless_core.gemini_client import (
    GeminiAPIError,
    GeminiModelClient,
    QuotaExhaustedError,
    Throttle,
    cost_usd,
    has_credentials,
)
from pagerless_core.model_client import ModelRefusedError

MSGS = [
    ChatMessage(role=Role.SYSTEM, content="be strict"),
    ChatMessage(role=Role.USER, content="grade this"),
]


def ok_body(text: str = "hello", **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "candidates": [
            {
                "content": {"parts": [{"text": "thinking...", "thought": True}, {"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 300,
            "thoughtsTokenCount": 200,
        },
        "modelVersion": "gemini-3.5-flash",
    }
    body.update(extra)
    return body


def rate_limited(delay: str = "3s", per_day: bool = False) -> httpx.Response:
    quota = "GenerateRequestsPerDayPerProjectPerModel" if per_day else "PerMinutePerProject"
    return httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "message": "Resource has been exhausted",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": quota}],
                    },
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay},
                ],
            }
        },
    )


class Recorder:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)


def make(
    responses: list[httpx.Response], **kw: Any
) -> tuple[GeminiModelClient, Recorder, list[float]]:
    rec = Recorder(responses)
    sleeps: list[float] = []
    client = GeminiModelClient(
        http=httpx.Client(transport=httpx.MockTransport(rec)),
        api_key="test-key",
        rpm=0,
        sleep=sleeps.append,
        **kw,
    )
    return client, rec, sleeps


def test_request_shape_and_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAGERLESS_MODEL_JUDGE", raising=False)
    client, rec, _ = make([httpx.Response(200, json=ok_body())])
    out = client.complete(MSGS, model="judge", max_tokens=2048)

    req = rec.requests[0]
    assert req.url.path == "/v1beta/models/gemini-3.5-flash:generateContent"
    assert req.headers["x-goog-api-key"] == "test-key"
    assert "key=" not in str(req.url)  # never in the URL, so it can't leak into logs
    body = json.loads(req.content)
    assert body["systemInstruction"] == {"parts": [{"text": "be strict"}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": "grade this"}]}]
    assert body["generationConfig"] == {
        "maxOutputTokens": 2048,
        "thinkingConfig": {"thinkingLevel": "low"},
    }
    # Thought parts are dropped; thinking tokens count as output (that's how they're billed).
    assert out.text == "hello" and out.model == "gemini-3.5-flash"
    assert (out.input_tokens, out.output_tokens) == (1000, 500)
    assert out.cost_usd == pytest.approx((1000 * 1.50 + 500 * 9.00) / 1e6)


def test_gemini_2_gets_temperature_not_thinking_level() -> None:
    client, rec, _ = make([httpx.Response(200, json=ok_body(modelVersion="gemini-2.5-flash"))])
    out = client.complete_model(MSGS, model_id="gemini-2.5-flash", temperature=0.0)
    config = json.loads(rec.requests[0].content)["generationConfig"]
    assert config == {"maxOutputTokens": 1024, "temperature": 0.0}
    assert out.cost_usd is None  # no verified price: Bench won't report a partial $ figure


def test_gemma_gets_temperature_not_thinking_level() -> None:
    # The API rejects thinkingLevel for Gemma ("not supported for this model").
    client, rec, _ = make([httpx.Response(200, json=ok_body(modelVersion="gemma-4-31b-it"))])
    client.complete_model(MSGS, model_id="gemma-4-31b-it", temperature=0.0)
    config = json.loads(rec.requests[0].content)["generationConfig"]
    assert config == {"maxOutputTokens": 1024, "temperature": 0.0}


def test_retries_rate_limit_using_server_delay() -> None:
    client, rec, sleeps = make(
        [rate_limited("3s"), httpx.Response(503, text="busy"), httpx.Response(200, json=ok_body())]
    )
    assert client.complete(MSGS, model="judge").text == "hello"
    assert len(rec.requests) == 3 and client.retries == 2
    assert sleeps[0] == pytest.approx(4.0)  # RetryInfo 3s + 1s margin
    assert 1.0 <= sleeps[1] <= 4.0  # jittered backoff for attempt 1 (base 2 * 2**1, x0.5..1)


def test_daily_quota_raises_without_retrying() -> None:
    client, rec, sleeps = make([rate_limited(per_day=True)])
    with pytest.raises(QuotaExhaustedError):
        client.complete(MSGS, model="judge")
    assert len(rec.requests) == 1 and sleeps == []


def test_gives_up_after_max_retries_and_does_not_retry_4xx() -> None:
    client, rec, _ = make([httpx.Response(500, text="x")] * 3, max_retries=2)
    with pytest.raises(GeminiAPIError, match="500"):
        client.complete(MSGS, model="judge")
    assert len(rec.requests) == 3

    bad = httpx.Response(400, json={"error": {"message": "API key not valid"}})
    client, rec, _ = make([bad])
    with pytest.raises(GeminiAPIError, match="API key not valid"):
        client.complete(MSGS, model="judge")
    assert len(rec.requests) == 1


def test_retries_transport_errors() -> None:
    calls: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("reset")
        return httpx.Response(200, json=ok_body())

    sleeps: list[float] = []
    client = GeminiModelClient(
        http=httpx.Client(transport=httpx.MockTransport(flaky)),
        api_key="k",
        rpm=0,
        sleep=sleeps.append,
    )
    assert client.complete(MSGS, model="judge").text == "hello"
    assert len(calls) == 2 and sleeps == [2.0]


@pytest.mark.parametrize(
    "body",
    [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]},
        {"candidates": []},
    ],
)
def test_blocked_responses_raise_refusal(body: dict[str, Any]) -> None:
    client, _, _ = make([httpx.Response(200, json=body)])
    with pytest.raises(ModelRefusedError):
        client.complete(MSGS, model="judge")


def test_thinking_that_eats_the_whole_budget_is_an_error_not_an_empty_answer() -> None:
    body = {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]}
    client, _, _ = make([httpx.Response(200, json=body)])
    with pytest.raises(GeminiAPIError, match="max_tokens"):
        client.complete(MSGS, model="judge")


def test_throttle_spaces_requests() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    clock: Callable[[], float] = lambda: now[0]  # noqa: E731
    t = Throttle(rpm=10, clock=clock, sleep=sleep)
    t.wait()
    now[0] += 1.0
    t.wait()
    now[0] += 10.0
    t.wait()
    assert sleeps == [pytest.approx(5.0)]  # 6 s interval, 1 s already passed; then no wait


def test_credentials_and_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert not has_credentials()
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        GeminiModelClient()
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert has_credentials()
    assert cost_usd("models/gemini-3.1-flash-lite-001", 1_000_000, 0) == pytest.approx(0.25)
