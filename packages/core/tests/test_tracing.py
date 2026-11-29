from __future__ import annotations

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from pagerless_core import ChatMessage, Completion, Role
from pagerless_core.tracing import (
    SpanKind,
    StageMetricsProcessor,
    TracedModelClient,
    continue_trace,
    inject_context,
    setup_telemetry,
    span,
)


class FixedClient:
    def __init__(self, cost: float | None, cached: bool = False) -> None:
        self.cost = cost
        self.cached = cached

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        return Completion(
            text="ok",
            model="claude-test",
            input_tokens=100,
            output_tokens=20,
            latency_ms=5.0,
            cost_usd=self.cost,
            cached=self.cached,
        )


MSG = [ChatMessage(role=Role.USER, content="hi")]


def test_spans_nest_into_one_trace_and_skip_none(spans: InMemorySpanExporter) -> None:
    with span("outer", attrs={"a": 1, "missing": None}), span("inner", SpanKind.RETRIEVER):
        pass
    inner, outer = spans.get_finished_spans()
    assert inner.context.trace_id == outer.context.trace_id
    assert inner.parent is not None and inner.parent.span_id == outer.context.span_id
    assert outer.attributes == {"openinference.span.kind": "CHAIN", "a": 1}
    assert inner.attributes is not None
    assert inner.attributes["openinference.span.kind"] == "RETRIEVER"


def test_exception_marks_span_as_error(spans: InMemorySpanExporter) -> None:
    with pytest.raises(RuntimeError), span("boom"):
        raise RuntimeError("index missing")
    (s,) = spans.get_finished_spans()
    assert s.status.status_code is StatusCode.ERROR
    assert s.events[0].name == "exception"


def test_traced_client_records_genai_attributes(spans: InMemorySpanExporter) -> None:
    TracedModelClient(FixedClient(cost=0.0008)).complete(MSG, model="copilot-answer")
    (s,) = spans.get_finished_spans()
    assert s.name == "chat copilot-answer"
    attrs = dict(s.attributes or {})
    assert attrs["gen_ai.request.model"] == "copilot-answer"
    assert attrs["gen_ai.response.model"] == "claude-test"
    assert attrs["gen_ai.usage.input_tokens"] == 100
    assert attrs["gen_ai.usage.output_tokens"] == 20
    assert attrs["pagerless.cost_usd"] == 0.0008
    assert attrs["openinference.span.kind"] == "LLM"


def test_unknown_cost_is_left_out_not_zero(spans: InMemorySpanExporter) -> None:
    TracedModelClient(FixedClient(cost=None)).complete(MSG, model="copilot-answer")
    (s,) = spans.get_finished_spans()
    assert "pagerless.cost_usd" not in (s.attributes or {})


def test_trace_continues_across_a_process_boundary(spans: InMemorySpanExporter) -> None:
    with span("alert.webhook") as root:
        headers = inject_context()  # what an HTTP client would send
    assert "traceparent" in headers
    # ... later, in the MCP server or the Gateway:
    with continue_trace(headers), span("gateway.request"):
        pass
    remote = spans.get_finished_spans()[-1]
    assert remote.context.trace_id == root.get_span_context().trace_id
    assert remote.parent is not None and remote.parent.span_id == root.get_span_context().span_id


def _metrics(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict[str, object], object]]]:
    data = reader.get_metrics_data()
    assert data is not None
    out: dict[str, list[tuple[dict[str, object], object]]] = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for p in m.data.data_points:
                    value = getattr(p, "value", None)
                    if value is None:
                        value = getattr(p, "count", None)
                    out.setdefault(m.name, []).append((dict(p.attributes or {}), value))
    return out


def test_stage_metrics_from_spans() -> None:
    reader = InMemoryMetricReader()
    provider = TracerProvider()
    provider.add_span_processor(StageMetricsProcessor(MeterProvider([reader]).get_meter("t")))
    tracer = provider.get_tracer("t")
    for cached in (False, True):
        with (
            tracer.start_as_current_span("copilot.ask"),
            tracer.start_as_current_span("chat copilot-answer") as s,
        ):
            s.set_attribute("gen_ai.request.model", "copilot-answer")
            s.set_attribute("gen_ai.usage.input_tokens", 100)
            s.set_attribute("gen_ai.usage.output_tokens", 20)
            s.set_attribute("pagerless.cost_usd", 0.001)
            s.set_attribute("pagerless.cache_hit", cached)
    m = _metrics(reader)

    stages = {a["stage"]: n for a, n in m["pagerless.stage.duration"]}
    assert stages == {"copilot.ask": 2, "chat copilot-answer": 2}
    assert m["pagerless.requests"] == [({"entrypoint": "copilot.ask", "error": "false"}, 2)]
    assert m["pagerless.cost_usd"] == [({"model": "copilot-answer"}, pytest.approx(0.002))]
    calls = {a["cache_hit"]: n for a, n in m["pagerless.model.calls"]}
    assert calls == {"false": 1, "true": 1}
    tokens = {a["direction"]: n for a, n in m["pagerless.tokens"]}
    assert tokens == {"input": 200, "output": 40}


def test_setup_is_off_without_an_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert setup_telemetry("test") is False


def test_gateway_backed_call_is_counted_once() -> None:
    reader = InMemoryMetricReader()
    provider = TracerProvider()
    provider.add_span_processor(StageMetricsProcessor(MeterProvider([reader]).get_meter("t")))
    tracer = provider.get_tracer("t")
    with tracer.start_as_current_span("copilot.ask"):
        for name, upstream in (("chat copilot-answer", True), ("gateway.request", False)):
            with tracer.start_as_current_span(name) as s:
                s.set_attribute("gen_ai.request.model", "copilot-answer")
                s.set_attribute("gen_ai.usage.input_tokens", 100)
                s.set_attribute("gen_ai.usage.output_tokens", 20)
                s.set_attribute("pagerless.cost_usd", 0.001)
                s.set_attribute("pagerless.metered_upstream", upstream)
    m = _metrics(reader)
    assert [n for _, n in m["pagerless.model.calls"]] == [1]
    assert m["pagerless.cost_usd"] == [({"model": "copilot-answer"}, pytest.approx(0.001))]


def test_traced_client_marks_gateway_calls_as_metered_upstream(spans: InMemorySpanExporter) -> None:
    class ViaGateway(FixedClient):
        metered_upstream = True

    TracedModelClient(ViaGateway(cost=0.001)).complete(MSG, model="copilot-answer")
    TracedModelClient(FixedClient(cost=0.001)).complete(MSG, model="copilot-answer")
    via, direct = (dict(s.attributes or {}) for s in spans.get_finished_spans())
    assert via["pagerless.metered_upstream"] is True
    assert "pagerless.metered_upstream" not in direct
