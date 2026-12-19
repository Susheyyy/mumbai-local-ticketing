"""Tracing verification tests for booking-service."""
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import tracing

_exporter = InMemorySpanExporter()
tracing.add_test_exporter(_exporter)


@pytest.fixture(autouse=True)
def clear_spans():
    _exporter.clear()
    yield
    _exporter.clear()


def test_health_is_excluded_from_tracing(client):
    r = client.get("/health")
    assert r.status_code == 200
    spans = _exporter.get_finished_spans()
    assert not any("/health" in s.name or (s.attributes or {}).get("url.path") == "/health" for s in spans)


def test_create_and_pay_emits_spans_propagates_traceparent_and_redacts_pii(client, fake):
    secret_email = "aaliya.commuter@example.com"
    r = client.post(
        "/api/v1/bookings",
        headers={"X-Correlation-Id": "cid-trace-1"},
        json={"eventId": 2, "seats": ["C010"], "customerEmail": secret_email},
    )
    assert r.status_code == 201
    booking_id = r.json()["bookingId"]

    # Outgoing HTTP call to Seat received W3C traceparent
    assert fake.calls
    _, _, seat_headers = fake.calls[0]
    assert "traceparent" in {k.lower(): v for k, v in seat_headers.items()}

    create_spans = _exporter.get_finished_spans()
    assert any(s.attributes.get("app.operation") == "create_booking" for s in create_spans)
    assert any(s.attributes.get("route.corridor") == "Central Line" for s in create_spans)
    assert any(s.attributes.get("db.system") for s in create_spans)

    # Ensure customer email never leaked into any span
    for s in create_spans:
        assert secret_email not in str(dict(s.attributes or {}))
        assert secret_email not in s.name

    create_server_span = next(
        s for s in create_spans if s.attributes.get("app.operation") == "create_booking"
    )
    create_trace_id = create_server_span.context.trace_id

    _exporter.clear()

    # Pay booking
    r2 = client.post(
        f"/api/v1/bookings/{booking_id}/pay",
        headers={"Idempotency-Key": "idem-trace-1", "X-Correlation-Id": "cid-trace-2"},
    )
    assert r2.status_code == 200
    pay_spans = _exporter.get_finished_spans()
    pay_span = next(s for s in pay_spans if s.name == "booking.pay")
    assert pay_span.attributes.get("booking.status") == "CONFIRMED"
    assert len(pay_span.links) == 1
    assert pay_span.links[0].context.trace_id == create_trace_id

    # Verify PII never leaked into pay spans either
    for s in pay_spans:
        assert secret_email not in str(dict(s.attributes or {}))


def test_refund_required_links_to_originating_booking_and_marks_error(client, fake):
    r = client.post(
        "/api/v1/bookings",
        json={"eventId": 1, "seats": ["A1"], "customerEmail": "limbo@example.com"},
    )
    assert r.status_code == 201
    booking_id = r.json()["bookingId"]
    create_span = next(
        s for s in _exporter.get_finished_spans()
        if s.attributes.get("app.operation") == "create_booking"
    )
    create_trace_id = create_span.context.trace_id
    _exporter.clear()

    # Simulate hold expiring while payment gateway took too long
    fake.seat_confirm_reject = True
    r2 = client.post(
        f"/api/v1/bookings/{booking_id}/pay",
        headers={"Idempotency-Key": "idem-limbo-1"},
    )
    assert r2.status_code == 409
    assert r2.json()["code"] == "HOLD_EXPIRED"

    spans = _exporter.get_finished_spans()
    refund_span = next(s for s in spans if s.name == "booking.refund_required")
    assert refund_span.status.status_code == StatusCode.ERROR
    assert refund_span.attributes.get("booking.refund_required") is True
    assert refund_span.attributes.get("booking.outcome") == "REFUND_REQUIRED"
    assert refund_span.attributes.get("error.code") == "HOLD_EXPIRED"
    assert refund_span.attributes.get("booking.amount_inr") == 35.0
    assert len(refund_span.links) == 1
    assert refund_span.links[0].context.trace_id == create_trace_id
    assert "limbo@example.com" not in str(dict(refund_span.attributes or {}))
