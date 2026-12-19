"""Tracing verification tests for payment-service."""
import sqlite3
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app import db, rules, tracing
from app.main import app

sqlite3.register_adapter(Decimal, lambda d: format(d, ".2f"))

_exporter = InMemorySpanExporter()
tracing.add_test_exporter(_exporter)
client = TestClient(app)


@pytest.fixture(autouse=True)
def payment_sqlite(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id VARCHAR(100) NOT NULL UNIQUE,
                amount DECIMAL(10, 2) NOT NULL,
                status VARCHAR(30) NOT NULL,
                gateway_response TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                idem_key VARCHAR(255) PRIMARY KEY,
                request_hash CHAR(64) NOT NULL,
                status VARCHAR(20) NOT NULL,
                response_code INTEGER NULL,
                response_body TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(rules, "engine", engine)
    _exporter.clear()
    yield
    _exporter.clear()
    engine.dispose()


def test_traceparent_propagates_to_gateway_and_db_spans_are_captured(monkeypatch):
    captured_headers = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured_headers.update(headers or {})
        return httpx.Response(
            200,
            json={"status": "APPROVED", "bookingId": json["bookingId"]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(rules.httpx, "post", fake_post)

    incoming_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    traceparent = f"00-{incoming_trace_id}-00f067aa0ba902b7-01"
    r = client.post(
        "/api/v1/payments",
        headers={
            "Idempotency-Key": "pay-trace-1",
            "X-Correlation-Id": "cid-pay-1",
            "traceparent": traceparent,
        },
        json={"bookingId": "b-pay-1", "amount": 70.00},
    )
    assert r.status_code == 201

    assert "traceparent" in {k.lower(): v for k, v in captured_headers.items()}
    assert incoming_trace_id in captured_headers.get("traceparent", captured_headers.get("Traceparent", ""))

    spans = _exporter.get_finished_spans()
    assert all(f"{s.context.trace_id:032x}" == incoming_trace_id for s in spans)
    assert any(s.attributes.get("app.operation") == "process_payment" for s in spans)
    assert any(s.attributes.get("db.system") for s in spans)


def test_gateway_failure_records_error_span(monkeypatch):
    def failing_post(url, json=None, headers=None, timeout=None):
        raise httpx.ConnectError("gateway unreachable")

    monkeypatch.setattr(rules.httpx, "post", failing_post)

    r = client.post(
        "/api/v1/payments",
        headers={"Idempotency-Key": "pay-trace-err"},
        json={"bookingId": "b-pay-err", "amount": 35.00},
    )
    assert r.status_code == 503
    spans = _exporter.get_finished_spans()
    server_span = next(s for s in spans if s.attributes.get("app.operation") == "process_payment")
    assert server_span.status.status_code == StatusCode.ERROR
    assert server_span.attributes.get("error.code") == "PAYMENT_GATEWAY_UNAVAILABLE"
