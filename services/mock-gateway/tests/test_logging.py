"""Tests for mock-gateway OTLP structured logging and PII redaction."""
import logging

from app import logging_setup
from app.main import log


def test_mock_gateway_logger_has_stdout_and_otlp_handler():
    assert len(log.handlers) >= 2
    assert any(isinstance(h, logging.StreamHandler) for h in log.handlers)
    assert any(isinstance(h, logging_setup._OTLPLoggingHandler) for h in log.handlers)


def test_mock_gateway_redacts_arbitrary_extra_pii():
    f = logging_setup._PIIRedactionFilter()
    record = logging.LogRecord(
        name="mock-gateway",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="gateway failure",
        args=(),
        exc_info=None,
    )
    record.idempotencyKey = "gw-idem-1"
    record.arbitrary_field = "buyer@example.com"
    assert f.filter(record) is True
    assert record.idempotencyKey == "[REDACTED]"
    assert record.arbitrary_field == "[REDACTED]"
