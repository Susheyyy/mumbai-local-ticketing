"""Tests for OTLP log handler creation and PII redaction in logging_setup."""
import logging

from app import logging_setup


def test_otlp_log_handler_is_created():
    handler = logging_setup._build_otlp_log_handler("booking-service")
    assert handler is not None
    assert isinstance(handler, logging.Handler)


def test_pii_redaction_covers_idempotency_key_and_arbitrary_extra_fields():
    f = logging_setup._PIIRedactionFilter()
    record = logging.LogRecord(
        name="booking-service",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="payment for %s",
        args=("commuter@example.com",),
        exc_info=None,
    )
    record.idempotencyKey = "secret-idem-123"
    record.customerEmail = "commuter@example.com"
    record.custom_note = "contact user.one@example.org for details"
    record.nested_payload = {"owner": "two@example.net", "idempotency_key": "k2"}

    assert f.filter(record) is True
    assert record.args == ("[REDACTED]",)
    assert record.idempotencyKey == "[REDACTED]"
    assert record.customerEmail == "[REDACTED]"
    assert "user.one@example.org" not in record.custom_note
    assert "[REDACTED]" in record.custom_note
    assert record.nested_payload == {"owner": "[REDACTED]", "idempotency_key": "[REDACTED]"}


def test_otlp_logging_handler_emits_redacted_attributes():
    captured = []

    class FakeOTelLogger:
        def emit(self, **kwargs):
            captured.append(kwargs)

    from opentelemetry import context as otel_context
    from opentelemetry.logs import SeverityNumber

    handler = logging_setup._OTLPLoggingHandler(
        FakeOTelLogger(), SeverityNumber, otel_context, level=logging.INFO
    )
    handler.addFilter(logging_setup._CorrelationFilter())
    handler.addFilter(logging_setup._PIIRedactionFilter())

    logger = logging.getLogger("test-otlp-emit")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False

    logger.info(
        "idempotent replay for alice@example.com",
        extra={"idempotencyKey": "idem-999", "custom_context": "bob@example.com"},
    )

    assert len(captured) == 1
    emitted = captured[0]
    assert "alice@example.com" not in emitted["body"]
    assert emitted["attributes"]["idempotencyKey"] == "[REDACTED]"
    assert emitted["attributes"]["custom_context"] == "[REDACTED]"
