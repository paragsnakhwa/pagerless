from __future__ import annotations

import json

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from pagerless_core import ChatMessage, Role
from pagerless_core.gateway_client import GatewayError, GatewayModelClient
from pagerless_core.model_client import ModelRefusedError
from pagerless_core.tracing import span
from pagerless_gateway.app import create_app
from pagerless_gateway.config import LimitSettings
from pagerless_gateway.testing import BagOfWordsEmbedder, make_config, make_stubs

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def body(text: str, model: str = "copilot-answer", **extra: object) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": text}], **extra}


async def make_client(cfg=None, **stub_kw):  # type: ignore[no-untyped-def]
    cfg = cfg or make_config()
    app = create_app(cfg, make_stubs(cfg, **stub_kw), BagOfWordsEmbedder())
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw"), ctx


async def test_chat_completion_shape_and_gateway_metadata() -> None:
    http, ctx = await make_client()
    r = await http.post("/v1/chat/completions", json=body("hello"))
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"]["role"] == "assistant"
    assert (
        data["usage"]["total_tokens"]
        == data["usage"]["prompt_tokens"] + data["usage"]["completion_tokens"]
    )
    assert data["pagerless"]["backend"] == "small" and data["pagerless"]["cache"] == "miss"
    again = (await http.post("/v1/chat/completions", json=body("hello"))).json()
    assert again["pagerless"]["cache"] == "hit-exact" and again["pagerless"]["backend"] is None
    await ctx.__aexit__(None, None, None)


async def test_error_statuses() -> None:
    cfg = make_config(limits=LimitSettings(tokens_per_minute=60, burst_tokens=300))
    http, ctx = await make_client(cfg)
    assert (await http.post("/v1/chat/completions", json=body("x", "nope"))).status_code == 404
    assert (
        await http.post("/v1/chat/completions", json={"model": "judge", "messages": []})
    ).status_code == 422
    first = await http.post("/v1/chat/completions", json=body("one", max_tokens=100))
    assert first.status_code == 200
    limited = await http.post("/v1/chat/completions", json=body("two", max_tokens=290))
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
    await ctx.__aexit__(None, None, None)


async def test_502_when_every_backend_is_down() -> None:
    http, ctx = await make_client(fail=True)
    r = await http.post("/v1/chat/completions", json=body("hello", "auto"))
    assert r.status_code == 502 and r.json()["error"]["type"] == "all_backends_failed"
    stats = (await http.get("/stats")).json()
    assert stats["counters"]["failures"] == 1
    await ctx.__aexit__(None, None, None)


async def test_models_and_health() -> None:
    http, ctx = await make_client()
    ids = {m["id"] for m in (await http.get("/v1/models")).json()["data"]}
    assert {"auto", "copilot-answer", "judge"} <= ids
    assert (await http.get("/healthz")).json() == {"status": "ok"}
    await ctx.__aexit__(None, None, None)


async def test_request_span_records_route_cache_and_joins_caller_trace(
    spans: InMemorySpanExporter,
) -> None:
    http, ctx = await make_client()
    with span("caller") as caller:
        headers = {}
        from pagerless_core.tracing import inject_context

        headers = inject_context()
        await http.post("/v1/chat/completions", json=body("hello"), headers=headers)
        await http.post("/v1/chat/completions", json=body("hello"), headers=headers)
        caller_trace = caller.get_span_context().trace_id
    finished = {s.name: s for s in spans.get_finished_spans() if s.name.startswith("gateway")}
    requests = [s for s in spans.get_finished_spans() if s.name == "gateway.request"]
    assert len(requests) == 2 and all(s.context.trace_id == caller_trace for s in requests)  # type: ignore[union-attr]
    miss, hit = requests
    assert (
        miss.attributes["pagerless.cache"] == "miss"
        and miss.attributes["pagerless.backend"] == "small"
    )  # type: ignore[index]
    assert (
        hit.attributes["pagerless.cache"] == "hit-exact"
        and hit.attributes["pagerless.cache_hit"] is True
    )  # type: ignore[index]
    assert miss.attributes["pagerless.route"] == "route-table"  # type: ignore[index]
    assert "gateway.cache.lookup" in finished and "gateway.backend small" in finished
    assert trace.get_current_span() is not None
    await ctx.__aexit__(None, None, None)


def test_gateway_model_client_roundtrip_and_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-client-id"] == "triage"
        payload = request.read()
        if b"refuse" in payload:
            return httpx.Response(422, json={"error": {"message": "declined"}})
        if b"slow" in payload:
            return httpx.Response(
                429, json={"error": {"message": "over"}}, headers={"retry-after": "7"}
            )
        return httpx.Response(
            200,
            json={
                "model": "small-1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                "pagerless": {"cache": "hit-semantic", "cost_usd": 0.001},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://gw")
    client = GatewayModelClient("http://gw", client_id="triage", http=http)

    def msg(t: str) -> list[ChatMessage]:
        return [ChatMessage(role=Role.USER, content=t)]

    c = client.complete(msg("hi"), model="auto")
    assert (c.text, c.cached, c.cost_usd, c.input_tokens) == ("ok", True, 0.001, 3)
    with pytest.raises(ModelRefusedError):
        client.complete(msg("refuse"), model="auto")
    with pytest.raises(GatewayError) as e:
        client.complete(msg("slow"), model="auto")
    assert e.value.status == 429 and e.value.retry_after_s == 7.0


def sse_events(text: str) -> list[object]:
    lines = [ln[len("data: ") :] for ln in text.splitlines() if ln.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    return [json.loads(ln) for ln in lines[:-1]]


async def test_streaming_returns_openai_chunks_with_usage_and_metadata() -> None:
    http, ctx = await make_client()
    r = await http.post("/v1/chat/completions", json=body("hello there", stream=True))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = sse_events(r.text)
    assert events[0]["choices"][0]["delta"]["role"] == "assistant"  # type: ignore[index]
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events)  # type: ignore[index]
    last = events[-1]
    assert last["choices"][0]["finish_reason"] == "stop"  # type: ignore[index]
    assert last["usage"]["completion_tokens"] > 0 and text  # type: ignore[index]
    assert last["pagerless"]["backend"] == "small"  # type: ignore[index]
    again = sse_events((await http.post("/v1/chat/completions",
                                       json=body("hello there", stream=True))).text)  # fmt: skip
    assert again[-1]["pagerless"]["cache"] == "hit-exact"  # type: ignore[index]
    await ctx.__aexit__(None, None, None)


async def test_streaming_errors() -> None:
    cfg = make_config(limits=LimitSettings(tokens_per_minute=60, burst_tokens=300))
    http, ctx = await make_client(cfg)
    too_big = await http.post("/v1/chat/completions", json=body("x", stream=True, max_tokens=400))
    assert too_big.status_code == 400  # can never fit the 300-token burst: not a 429
    await http.post("/v1/chat/completions", json=body("x", stream=True, max_tokens=290))
    limited = await http.post("/v1/chat/completions", json=body("y", stream=True, max_tokens=290))
    assert limited.status_code == 429  # checked before the stream starts
    await ctx.__aexit__(None, None, None)

    http, ctx = await make_client(fail=True)
    down = await http.post("/v1/chat/completions", json=body("x", stream=True, max_tokens=10))
    assert down.status_code == 200  # headers are sent before the backend is called
    assert sse_events(down.text)[-1]["error"]["type"] == "all_backends_failed"  # type: ignore[index]
    await ctx.__aexit__(None, None, None)


async def test_connection_recycling_header() -> None:
    """With max_requests_per_connection=1 every answer asks the client to reconnect (so a
    Kubernetes Service can spread clients over new replicas); without it, none does."""
    for every, expect in ((1, "close"), (None, None)):
        http, ctx = await make_client(make_config(max_requests_per_connection=every))
        r = await http.post("/v1/chat/completions", json=body(f"hello {every}"))
        assert r.status_code == 200
        assert r.headers.get("connection") == expect
        assert (await http.get("/healthz")).headers.get("connection") == expect
        await ctx.__aexit__(None, None, None)
