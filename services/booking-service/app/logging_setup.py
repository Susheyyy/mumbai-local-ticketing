"""JSON logs to the console, with correlation id, trace id, and PII redaction."""
import logging
from collections.abc import Mapping
import os
import re
import sys
from contextvars import ContextVar
from pythonjsonlogger import jsonlogger

correlation_id_var: ContextVar[str] = ContextVar("correlation_id", default="-")

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_PII_KEYS = frozenset({
    "customeremail",
    "customer_email",
    "email",
    "recipient",
    "phone",
    "mobile",
    "token",
    "password",
    "passwd",
    "secret",
    "authorization",
    "cookie",
    "idempotencykey",
    "idempotency_key",
    "idem_key",
    "idemkey",
    "apikey",
    "setcookie",
})
_STD_LOG_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {"message", "asctime"}
_CONTEXT_ATTRS = frozenset({"correlationId", "trace_id", "span_id", "service"})


def _is_sensitive_key(key: str) -> bool:
    norm = key.lower().replace("-", "_")
    return (
        norm in _PII_KEYS
        or re.sub(r"[^a-z0-9]", "", norm) in _PII_KEYS
        or "email" in norm
        or "idempotency" in norm
        or "password" in norm
        or "secret" in norm
        or "token" in norm
    )


def _scrub_value(value, depth=0):
    if depth > 16:
        return "[REDACTED]"
    if isinstance(value, str):
        return _EMAIL_RE.sub("[REDACTED]", value)
    if isinstance(value, Mapping):
        return {
            k: "[REDACTED]" if _is_sensitive_key(str(k)) else _scrub_value(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(v, depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(v, depth + 1) for v in value)
    return value


def _to_otel_attr_value(value):
    if isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [v if isinstance(v, (str, bool, int, float)) else str(v) for v in value]
    return str(value)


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
        record.msg = _scrub_value(record.msg)
        record.args = _scrub_value(record.args)
        record.correlationId = _scrub_value(getattr(record, "correlationId", "-"))
        for key in list(record.__dict__.keys()):
            if key in _STD_LOG_ATTRS or key in _CONTEXT_ATTRS:
                continue
            if _is_sensitive_key(key):
                record.__dict__[key] = "[REDACTED]"
            else:
                record.__dict__[key] = _scrub_value(record.__dict__[key])
        return True


class _OTLPLoggingHandler(logging.Handler):
    """Bridge Python logging records to OpenTelemetry SDK Logger.emit."""

    def __init__(self, otel_logger, severity_enum, otel_context_mod, level: int = logging.INFO):
        super().__init__(level=level)
        self._otel_logger = otel_logger
        self._severity = severity_enum
        self._otel_context = otel_context_mod

    def _map_severity(self, levelno: int):
        if levelno >= logging.CRITICAL:
            return self._severity.FATAL
        if levelno >= logging.ERROR:
            return self._severity.ERROR
        if levelno >= logging.WARNING:
            return self._severity.WARN
        if levelno >= logging.INFO:
            return self._severity.INFO
        return self._severity.DEBUG

    def emit(self, record: logging.LogRecord) -> None:
        try:
            attrs = {}
            for key, val in record.__dict__.items():
                if key in _STD_LOG_ATTRS or val is None:
                    continue
                attrs[key] = _to_otel_attr_value(val)
            self._otel_logger.emit(
                timestamp=int(record.created * 1e9),
                context=self._otel_context.get_current(),
                severity_number=self._map_severity(record.levelno),
                severity_text=record.levelname,
                body=record.getMessage(),
                attributes=attrs,
            )
        except Exception:
            self.handleError(record)


def _logs_endpoint() -> str:
    explicit = os.getenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "").strip()
    if explicit:
        return explicit
    base = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if base:
        base = base.rstrip("/")
        return base if base.endswith("/v1/logs") else f"{base}/v1/logs"
    return "http://otel-collector:4318/v1/logs"


def _build_otlp_log_handler(service_name: str) -> logging.Handler | None:
    """Attach an OTLP HTTP log handler exporting to otel-collector -> Loki."""
    endpoint = _logs_endpoint()
    try:
        from opentelemetry import context as otel_context
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
        from opentelemetry.logs import SeverityNumber
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource

        provider = LoggerProvider(resource=Resource.create({"service.name": service_name}))
        provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint, timeout=2))
        )
        otlp_handler = _OTLPLoggingHandler(
            provider.get_logger(service_name),
            SeverityNumber,
            otel_context,
            level=logging.INFO,
        )
    except ImportError:
        try:
            # Fallback for older OTel Python SDK (e.g. 1.28.2 in pinned Docker images)
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
            from opentelemetry.sdk.resources import Resource

            provider = LoggerProvider(resource=Resource.create({"service.name": service_name}))
            provider.add_log_record_processor(
                BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint, timeout=2))
            )
            otlp_handler = LoggingHandler(level=logging.INFO, logger_provider=provider)
        except ImportError as exc:
            sys.stderr.write(f"[logging_setup] OTLP log export disabled: {exc}\n")
            return None

    otlp_handler.addFilter(_CorrelationFilter())
    otlp_handler.addFilter(_PIIRedactionFilter())
    return otlp_handler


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
