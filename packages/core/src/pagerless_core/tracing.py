"""One trace per request or incident: OpenTelemetry setup, span helpers, and stage metrics.

Every service opens spans through ``span()`` and wraps its ``ModelClient`` in
``TracedModelClient``. Spans nest through OpenTelemetry's context, so a Copilot call made
inside a Triage tool call lands in the same trace without either side knowing about the
other. Across processes (webhook -> MCP server -> Gateway), ``inject_context()`` and
``extract_context()`` carry the W3C ``traceparent`` header.

Telemetry is off unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set (standard OTel variable,
e.g. ``http://localhost:4318`` for the Compose collector). With it off, spans are no-ops and
cost nothing measurable, so tests and CI need no collector.

Attribute names:
- ``gen_ai.*`` follow the OTel GenAI semantic conventions (model, tokens).
- ``openinference.span.kind`` and ``llm.*`` / ``retrieval.documents.*`` are OpenInference
  names that Arize Phoenix uses to draw LLM and retriever spans; they duplicate a few
  values so the primary viewer shows tokens and retrieved documents without a mapping layer.
- ``pagerless.*`` is ours: cost, abstention, stage details.

Prompt and completion text are not recorded (GenAI conventions make content capture opt-in);
only the user's question and the final answer are, as ``input.value`` / ``output.value``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from enum import StrEnum

from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.metrics import Meter
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, StatusCode
from opentelemetry.util.types import AttributeValue

from pagerless_core.model_client import ChatMessage, Completion, ModelClient

TRACER_NAME = "pagerless"

# Stage latency buckets in ms. The SDK default jumps from 1000 to 2500, so a 1.1 s rerank
# would read as ~2.4 s at p95; these cover BM25 (sub-ms) to a slow model call (30 s).
STAGE_BUCKETS_MS = (
    1, 2, 5, 10, 25, 50, 75, 100, 150, 250, 400, 600, 800,
    1000, 1200, 1500, 2000, 3000, 5000, 10000, 30000,
)  # fmt: skip

# Attribute keys used in more than one place.
COST_USD = "pagerless.cost_usd"
CACHE_HIT = "pagerless.cache_hit"
LOGICAL_MODEL = "gen_ai.request.model"
METERED_UPSTREAM = "pagerless.metered_upstream"
INPUT_TOKENS = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS = "gen_ai.usage.output_tokens"


class SpanKind(StrEnum):
    """OpenInference span kinds; Phoenix picks an icon and a detail view from these."""

    CHAIN = "CHAIN"
    AGENT = "AGENT"
    TOOL = "TOOL"
    RETRIEVER = "RETRIEVER"
    RERANKER = "RERANKER"
    LLM = "LLM"


Attrs = Mapping[str, AttributeValue | None]


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER_NAME)


def set_attributes(s: Span, attrs: Attrs) -> None:
    """Set attributes, skipping None so "unknown" never shows up as a fake value."""
    for key, value in attrs.items():
        if value is not None:
            s.set_attribute(key, value)


@contextmanager
def span(name: str, kind: SpanKind = SpanKind.CHAIN, attrs: Attrs | None = None) -> Iterator[Span]:
    """Open a span as a child of the current one (or a new trace if there is none).

    Exceptions are recorded on the span, which is marked as an error, and re-raised.
    """
    with tracer().start_as_current_span(name) as s:
        s.set_attribute("openinference.span.kind", kind.value)
        if attrs:
            set_attributes(s, attrs)
        yield s


def record_completion(s: Span, completion: Completion, logical_model: str) -> None:
    """GenAI attributes for one model call. Cost is left out when the price is unknown."""
    set_attributes(
        s,
        {
            "gen_ai.operation.name": "chat",
            LOGICAL_MODEL: logical_model,
            "gen_ai.response.model": completion.model,
            INPUT_TOKENS: completion.input_tokens,
            OUTPUT_TOKENS: completion.output_tokens,
            COST_USD: completion.cost_usd,
            CACHE_HIT: completion.cached,
            "pagerless.model_latency_ms": completion.latency_ms,
            # OpenInference duplicates, for Phoenix's LLM view.
            "llm.model_name": completion.model,
            "llm.token_count.prompt": completion.input_tokens,
            "llm.token_count.completion": completion.output_tokens,
            "llm.token_count.total": completion.input_tokens + completion.output_tokens,
        },
    )


class TracedModelClient:
    """Wraps any ``ModelClient`` so every model call is a ``chat <logical model>`` span.

    The Gateway emits its own ``gateway.request`` span, a child of this one. Both carry
    token counts, so when the inner client is a ``GatewayModelClient`` this span is marked
    ``pagerless.metered_upstream`` and ``StageMetricsProcessor`` leaves its tokens, cost and
    call count to the Gateway's span (which knows the real backend and cache result).
    """

    def __init__(self, inner: ModelClient) -> None:
        self._inner = inner

    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        with span(f"chat {model}", SpanKind.LLM, {LOGICAL_MODEL: model}) as s:
            completion = self._inner.complete(
                messages, model=model, max_tokens=max_tokens, temperature=temperature
            )
            record_completion(s, completion, model)
            if getattr(self._inner, "metered_upstream", False):
                s.set_attribute(METERED_UPSTREAM, True)
            return completion


def hits_attributes(prefix: str, ids: Sequence[str], scores: Sequence[float]) -> Attrs:
    """Ranked results as attributes: ``<prefix>.ids`` / ``.scores`` lists, plus
    OpenInference ``retrieval.documents.N.document.*`` so Phoenix lists them."""
    attrs: dict[str, AttributeValue | None] = {
        f"{prefix}.count": len(ids),
        f"{prefix}.ids": list(ids),
        f"{prefix}.scores": [round(s, 4) for s in scores],
    }
    for i, (doc_id, score) in enumerate(zip(ids, scores, strict=True)):
        attrs[f"retrieval.documents.{i}.document.id"] = doc_id
        attrs[f"retrieval.documents.{i}.document.score"] = round(score, 4)
    return attrs


# --- Cross-process propagation ------------------------------------------------------------


def inject_context() -> dict[str, str]:
    """Headers (``traceparent``) that let another process continue the current trace."""
    carrier: dict[str, str] = {}
    inject(carrier)
    return carrier


@contextmanager
def continue_trace(headers: Mapping[str, str]) -> Iterator[None]:
    """Make spans opened inside this block children of the caller's span (from headers)."""
    token = otel_context.attach(extract(headers))
    try:
        yield
    finally:
        otel_context.detach(token)


# --- Stage metrics for Grafana -------------------------------------------------------------


class StageMetricsProcessor(SpanProcessor):
    """Turns finished spans into Prometheus-friendly metrics, so services write spans only.

    - ``pagerless.stage.duration`` (ms histogram) per span name: per-stage latency
    - ``pagerless.requests`` per root span name: request count, the denominator for $/request
    - ``pagerless.cost_usd`` summed from model-call spans that know their price
    - ``pagerless.model.calls`` by logical model and cache hit: cache hit rate
      (model-call spans marked ``pagerless.metered_upstream`` are skipped: the Gateway's
      span counts that call)
    - ``pagerless.tokens`` by logical model and direction
    """

    def __init__(self, meter: Meter) -> None:
        self._duration = meter.create_histogram("pagerless.stage.duration", unit="ms")
        self._requests = meter.create_counter("pagerless.requests")
        self._cost = meter.create_counter("pagerless.cost_usd")
        self._model_calls = meter.create_counter("pagerless.model.calls")
        self._tokens = meter.create_counter("pagerless.tokens")

    def on_end(self, span: ReadableSpan) -> None:
        if span.start_time is None or span.end_time is None:
            return
        attrs = span.attributes or {}
        error = span.status.status_code is StatusCode.ERROR
        labels = {"stage": span.name, "error": str(error).lower()}
        self._duration.record((span.end_time - span.start_time) / 1e6, labels)
        if span.parent is None:
            self._requests.add(1, {"entrypoint": span.name, "error": str(error).lower()})
        model = attrs.get(LOGICAL_MODEL)
        if model is None or INPUT_TOKENS not in attrs or attrs.get(METERED_UPSTREAM):
            return
        m = str(model)
        cache_hit = str(attrs.get(CACHE_HIT, False)).lower()
        self._model_calls.add(1, {"model": m, "cache_hit": cache_hit})
        for key, direction in ((INPUT_TOKENS, "input"), (OUTPUT_TOKENS, "output")):
            value = attrs.get(key)
            if isinstance(value, int):
                self._tokens.add(value, {"model": m, "direction": direction})
        cost = attrs.get(COST_USD)
        if isinstance(cost, float | int):
            self._cost.add(float(cost), {"model": m})


# --- Setup ----------------------------------------------------------------------------------

_providers: tuple[TracerProvider, MeterProvider] | None = None


def telemetry_enabled() -> bool:
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


def setup_telemetry(service_name: str) -> bool:
    """Export spans and stage metrics over OTLP/HTTP if ``OTEL_EXPORTER_OTLP_ENDPOINT`` is
    set. Returns whether telemetry is on. Safe to call more than once.

    Metrics use delta temporality: CLI runs are short-lived processes, and the collector's
    ``deltatocumulative`` processor adds their deltas into one series Prometheus can rate().
    """
    global _providers
    if _providers is not None:
        return True
    if not telemetry_enabled():
        return False
    # Imported here so the exporter's HTTP stack is not loaded when telemetry is off.
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    # Phoenix files traces under a project named by this attribute.
    resource = Resource.create(
        {"service.name": service_name, "openinference.project.name": "pagerless"}
    )
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(
            preferred_temporality={
                Counter: AggregationTemporality.DELTA,
                Histogram: AggregationTemporality.DELTA,
            }
        ),
        export_interval_millis=5_000,
    )
    buckets = View(
        instrument_name="pagerless.stage.duration",
        aggregation=ExplicitBucketHistogramAggregation(STAGE_BUCKETS_MS),
    )
    meter_provider = MeterProvider(resource=resource, metric_readers=[reader], views=[buckets])
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    tracer_provider.add_span_processor(StageMetricsProcessor(meter_provider.get_meter(TRACER_NAME)))
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)
    _providers = (tracer_provider, meter_provider)
    return True


def shutdown_telemetry() -> None:
    """Flush pending spans and metrics. Call before a CLI exits."""
    global _providers
    if _providers is None:
        return
    tracer_provider, meter_provider = _providers
    tracer_provider.shutdown()  # ends the span pipeline first, so its metrics are recorded
    meter_provider.shutdown()
    _providers = None
