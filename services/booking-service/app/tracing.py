"""OpenTelemetry tracing setup, PII redaction, and Span Link helpers for booking-service."""
from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from typing import Any, Mapping, Sequence

from fastapi import FastAPI
from opentelemetry import propagate, trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Link, SpanContext, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_SENSITIVE_KEYS = frozenset({
    "email",
    "customer_email",
    "customeremail",
    "recipient",
    "phone",
    "mobile",
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
})

_CORRIDORS = {
    1: "Western Line",
    2: "Central Line",
    3: "Harbour Line",
}

_lock = threading.Lock()
_provider: TracerProvider | None = None
_httpx_instrumented = False
_sqlalchemy_instrumented = False
_booking_contexts: OrderedDict[str, SpanContext] = OrderedDict()
_MAX_CONTEXTS = 10000


def corridor_name(event_id: int | None) -> str:
    if event_id is None:
        return "unknown"
    return _CORRIDORS.get(event_id, f"event-{event_id}")


def redact_value(key: str, value: Any) -> Any:
    """Mask PII keys and email patterns before any span leaves the service."""
    key_norm = key.lower().split(".")[-1]
    if key_norm in _SENSITIVE_KEYS or "email" in key_norm:
        return "[REDACTED]"
    if isinstance(value, str):
        return _EMAIL_RE.sub("[REDACTED]", value)
    if isinstance(value, (list, tuple)):
        return type(value)(
            _EMAIL_RE.sub("[REDACTED]", v) if isinstance(v, str) else v
            for v in value
        )
    return value


def _redact_attrs(attrs: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not attrs:
        return dict(attrs) if attrs is not None else None
    return {k: redact_value(k, v) for k, v in attrs.items()}


class PIIRedactingSpanExporter(SpanExporter):
    """Wraps a SpanExporter to scrub emails and sensitive attributes from spans."""

    def __init__(self, delegate: SpanExporter):
        self._delegate = delegate

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        redacted: list[ReadableSpan] = []
        for span in spans:
            events = [
                Event(
                    name=ev.name,
                    attributes=_redact_attrs(ev.attributes),
                    timestamp=ev.timestamp,
                )
                for ev in span.events
            ]
            links = [
                Link(context=lk.context, attributes=_redact_attrs(lk.attributes))
                for lk in span.links
            ]
            status_desc = (
                _EMAIL_RE.sub("[REDACTED]", span.status.description)
                if span.status.description
                else span.status.description
            )
            redacted.append(
                ReadableSpan(
                    name=span.name,
                    context=span.context,
                    parent=span.parent,
                    resource=span.resource,
                    attributes=_redact_attrs(span.attributes),
                    events=events,
                    links=links,
                    kind=span.kind,
                    instrumentation_info=span.instrumentation_info,
                    status=Status(span.status.status_code, status_desc),
                    start_time=span.start_time,
                    end_time=span.end_time,
                    instrumentation_scope=span.instrumentation_scope,
                )
            )
        return self._delegate.export(redacted)

    def shutdown(self) -> None:
        self._delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._delegate.force_flush(timeout_millis)


def _traces_endpoint(raw: str) -> str:
    base = raw.strip().rstrip("/")
    if base.endswith("/v1/traces"):
        return base
    return f"{base}/v1/traces"


def get_tracer(name: str = "booking-service") -> trace.Tracer:
    return trace.get_tracer(name)


def init_tracer_provider(service_name: str = "booking-service") -> TracerProvider:
    global _provider
    with _lock:
        if _provider is not None:
            return _provider

        propagate.set_global_textmap(
            CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])
        )
        resource = Resource.create({
            "service.name": os.getenv("OTEL_SERVICE_NAME", service_name),
            "service.namespace": "mumbai-local",
            "deployment.environment": os.getenv("DEPLOYMENT_ENV", "hackathon"),
        })
        provider = TracerProvider(resource=resource)

        otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if otlp_endpoint:
            exporter = OTLPSpanExporter(endpoint=_traces_endpoint(otlp_endpoint))
            provider.add_span_processor(
                BatchSpanProcessor(PIIRedactingSpanExporter(exporter))
            )

        trace.set_tracer_provider(provider)
        _provider = provider
        return provider


def setup_tracing(app: FastAPI, service_name: str = "booking-service") -> TracerProvider:
    global _httpx_instrumented, _sqlalchemy_instrumented
    provider = init_tracer_provider(service_name)

    if not getattr(app, "_otel_instrumented", False):
        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=provider,
            excluded_urls="/health,health",
            exclude_spans=["receive", "send"],
        )
        app._otel_instrumented = True

    with _lock:
        if not _httpx_instrumented:
            HTTPXClientInstrumentor().instrument(tracer_provider=provider)
            _httpx_instrumented = True
        if not _sqlalchemy_instrumented:
            SQLAlchemyInstrumentor().instrument(tracer_provider=provider)
            _sqlalchemy_instrumented = True

    return provider


def add_test_exporter(exporter: SpanExporter) -> SimpleSpanProcessor:
    """Attach a synchronous PII-redacting test exporter to the active TracerProvider."""
    provider = init_tracer_provider()
    processor = SimpleSpanProcessor(PIIRedactingSpanExporter(exporter))
    provider.add_span_processor(processor)
    return processor


def set_span_attributes(**attrs: Any) -> None:
    span = trace.get_current_span()
    if not span.is_recording():
        return
    for key, value in attrs.items():
        if value is not None:
            span.set_attribute(key, redact_value(key, value))


def mark_span_error(code: str, status_code: int, message: str | None = None) -> None:
    span = trace.get_current_span()
    if not span.is_recording():
        return
    span.set_attribute("error.code", code)
    span.set_attribute("http.response.status_code", status_code)
    if status_code >= 500:
        span.set_status(Status(StatusCode.ERROR, redact_value("error.message", message or code)))


def record_booking_context(booking_id: str, span_ctx: SpanContext | None = None) -> None:
    ctx = span_ctx or trace.get_current_span().get_span_context()
    if not ctx or not ctx.is_valid:
        return
    with _lock:
        _booking_contexts[booking_id] = ctx
        _booking_contexts.move_to_end(booking_id)
        while len(_booking_contexts) > _MAX_CONTEXTS:
            _booking_contexts.popitem(last=False)


def get_booking_context(booking_id: str) -> SpanContext | None:
    with _lock:
        return _booking_contexts.get(booking_id)
