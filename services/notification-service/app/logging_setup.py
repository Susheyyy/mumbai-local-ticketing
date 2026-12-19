"""JSON logs to the console, with correlation id, trace id, and PII redaction."""
import logging
import os
import re
import sys
from contextvars import ContextVar
from pythonjsonlogger import jsonlogger

correlation_id_var: ContextVar[str] = ContextVar("correlation_id", default="-")

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_PII_KEYS = (
    "customerEmail",
    "customer_email",
    "email",
    "recipient",
    "phone",
    "token",
    "password",
    "authorization",
    "cookie",
    "idempotencyKey",
    "idempotency_key",
)


def get_current_trace_context() -> tuple[str | None, str | None]:
    """Return active OTel (trace_id, span_id) as hex strings, or (None, None)."""
    try:
        from opentelemetry import trace
        ctx = trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid:
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except ImportError:
        pass
    return None, None


def get_current_trace_id() -> str | None:
    """Return the active OTel trace_id as 32-char hex, or None if unavailable."""
    tid, _ = get_current_trace_context()
    return tid


class _CorrelationFilter(logging.Filter):
    def filter(self, record):
        tid, sid = get_current_trace_context()
        record.correlationId = correlation_id_var.get()
        record.trace_id = tid or "-"
        record.span_id = sid or "-"
        record.service = record.name
        return True


class _PIIRedactionFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = _EMAIL_RE.sub("[REDACTED]", record.msg)
        if record.args and isinstance(record.args, tuple):
            record.args = tuple(
                _EMAIL_RE.sub("[REDACTED]", a) if isinstance(a, str) else a
                for a in record.args
            )
        for key in _PII_KEYS:
            if hasattr(record, key):
                setattr(record, key, "[REDACTED]")
        return True


def _build_otlp_log_handler(service_name: str) -> logging.Handler | None:
    """Attach an OTLP HTTP log handler exporting to otel-collector -> Loki."""
    endpoint = os.getenv(
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "http://otel-collector:4318/v1/logs",
    )
    try:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource

        provider = LoggerProvider(resource=Resource.create({"service.name": service_name}))
        provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint))
        )
        otlp_handler = LoggingHandler(level=logging.INFO, logger_provider=provider)
        otlp_handler.addFilter(_CorrelationFilter())
        otlp_handler.addFilter(_PIIRedactionFilter())
        return otlp_handler
    except ImportError as exc:
        sys.stderr.write(f"[logging_setup] OTLP log export disabled: {exc}\n")
        return None


def setup_logging(service_name: str) -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        jsonlogger.JsonFormatter(
            "%(asctime)s %(levelname)s %(service)s %(name)s %(correlationId)s %(trace_id)s %(span_id)s %(message)s"
        )
    )
    handler.addFilter(_CorrelationFilter())
    handler.addFilter(_PIIRedactionFilter())
    logger = logging.getLogger(service_name)
    handlers: list[logging.Handler] = [handler]
    otlp_handler = _build_otlp_log_handler(service_name)
    if otlp_handler is not None:
        handlers.append(otlp_handler)
    logger.handlers = handlers
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger
