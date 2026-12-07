from __future__ import annotations

import json

import httpx
import pytest

from pagerless_core import ChatMessage, Completion, Role
from pagerless_core.gemini_client import GeminiAPIError, QuotaExhaustedError
from pagerless_gateway.backends import OpenAICompatBackend, ProviderBackend, cost_usd
from pagerless_gateway.config import BackendSpec, Price, default_config, load_config
from pagerless_gateway.errors import BackendError

pytestmark = pytest.mark.anyio

MSGS = [ChatMessage(role=Role.USER, content="hi")]
SPEC = BackendSpec(
    name="b", kind="openai-compat", model_id="m", base_url="http://x/v1/",
    price=Price(input=1.0, output=2.0),
)  # fmt: skip


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def openai_backend(handler) -> OpenAICompatBackend:  # type: ignore[no-untyped-def]
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatBackend(SPEC, http)


async def test_openai_compat_parses_usage_and_prices_it() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://x/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "model": "m-001",
                "choices": [{"message": {"content": "yo"}}],
                "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 500_000},
            },
        )

    c = await openai_backend(handler).complete(MSGS, max_tokens=10, temperature=0)
    assert (c.text, c.model) == ("yo", "m-001")
    assert c.cost_usd == pytest.approx(2.0)  # 1M in at $1 + 0.5M out at $2


@pytest.mark.parametrize(("status", "retryable"), [(429, True), (503, True), (400, False)])
async def test_openai_compat_error_classes(status: int, retryable: bool) -> None:
    backend = openai_backend(lambda r: httpx.Response(status))
    with pytest.raises(BackendError) as e:
        await backend.complete(MSGS, max_tokens=10, temperature=0)
    assert e.value.retryable is retryable


async def test_openai_compat_transport_error_is_retryable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(BackendError) as e:
        await openai_backend(boom).complete(MSGS, max_tokens=10, temperature=0)
    assert e.value.retryable


class FakeProvider:
    def __init__(self, result: Completion | Exception) -> None:
        self.result = result

    def complete_model(self, messages: list[ChatMessage], **kw: object) -> Completion:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def test_provider_backend_maps_provider_errors() -> None:
    ok = Completion(text="a", model="m", input_tokens=1, output_tokens=1, latency_ms=1)
    done = await ProviderBackend(SPEC, FakeProvider(ok)).complete(MSGS, max_tokens=5, temperature=0)
    assert done.text == "a"
    cases = [
        (QuotaExhaustedError("daily"), True),
        (GeminiAPIError(503, "busy"), True),
        (GeminiAPIError(400, "bad"), False),
        (httpx.ReadTimeout("slow"), True),
    ]
    for exc, retryable in cases:
        backend = ProviderBackend(SPEC, FakeProvider(exc))
        with pytest.raises(BackendError) as e:
            await backend.complete(MSGS, max_tokens=5, temperature=0)
        assert e.value.retryable is retryable


def test_cost_unknown_without_a_price() -> None:
    assert cost_usd(SPEC.model_copy(update={"price": None}), 10, 10) is None


def test_default_config_is_valid_and_groq_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PAGERLESS_SIFT_URL", raising=False)
    cfg = default_config()
    assert {b.name for b in cfg.backends} == {"gemini-flash-lite", "gemini-flash"}
    monkeypatch.setenv("GROQ_API_KEY", "k")
    assert "groq-llama" in default_config().routes["cheap"]


def test_sift_route_is_the_local_model_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAGERLESS_SIFT_URL", raising=False)
    assert "sift" not in default_config().routes  # no Gemini stand-in: Sift off means raw path
    monkeypatch.setenv("PAGERLESS_SIFT_URL", "http://localhost:8091/v1")
    cfg = default_config()
    assert cfg.routes["sift"] == ["sift-local"]  # no frontier fallback on purpose
    spec = cfg.backend("sift-local")
    assert (spec.kind, spec.base_url, spec.model_id) == (
        "openai-compat",
        "http://localhost:8091/v1",
        "sift",
    )


def test_yaml_config_is_validated(tmp_path) -> None:  # type: ignore[no-untyped-def]
    bad = tmp_path / "g.yaml"
    bad.write_text(
        "backends: [{name: a, kind: gemini, model_id: m}]\nroutes: {cheap: [a], frontier: [zzz]}\n"
    )
    with pytest.raises(ValueError, match="unknown backends"):
        load_config(bad)


async def test_openai_compat_stream_parses_sse_and_usage() -> None:
    sse = (
        'data: {"model":"m-001","choices":[{"delta":{"role":"assistant"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"Pool "}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"exhausted"}}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":1000000,"completion_tokens":0}}\n\n'
        "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        assert sent["stream"] is True and sent["stream_options"] == {"include_usage": True}
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    out = [p async for p in openai_backend(handler).stream(MSGS, max_tokens=10, temperature=0)]
    assert out[:2] == ["Pool ", "exhausted"]
    final = out[-1]
    assert isinstance(final, Completion) and final.text == "Pool exhausted"
    assert final.model == "m-001" and final.cost_usd == pytest.approx(1.0)


async def test_openai_compat_stream_reads_to_eof_so_the_connection_is_reused() -> None:
    # Stopping at [DONE] left the body unread, so httpx closed the pooled connection and every
    # streamed request paid a new TLS handshake (+400 ms first token against vLLM on RunPod).
    done = False

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            nonlocal done
            yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            yield b'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}\n\n'
            yield b"data: [DONE]\n\n"
            done = True

    backend = openai_backend(lambda r: httpx.Response(200, stream=Body()))
    [p async for p in backend.stream(MSGS, max_tokens=10, temperature=0)]
    assert done


async def test_openai_compat_stream_http_error_is_a_backend_error() -> None:
    backend = openai_backend(lambda r: httpx.Response(503))
    with pytest.raises(BackendError) as e:
        [p async for p in backend.stream(MSGS, max_tokens=10, temperature=0)]
    assert e.value.retryable
