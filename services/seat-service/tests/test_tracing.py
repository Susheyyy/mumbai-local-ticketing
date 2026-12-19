"""Tracing verification tests for seat-service."""
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import config, expiry_job, tracing
from app.main import app

_exporter = InMemorySpanExporter()
tracing.add_test_exporter(_exporter)
client = TestClient(app)


@pytest.fixture(autouse=True)
def clear_spans():
    _exporter.clear()
    yield
    _exporter.clear()


def test_expiry_job_emits_no_spans_when_nothing_expired():
    assert expiry_job._run_expiry_sweep() == (0, [])
    assert _exporter.get_finished_spans() == ()


def test_expiry_job_links_to_originating_hold_trace(monkeypatch):
    monkeypatch.setattr(config, "HOLD_SECONDS", -5)
    r = client.post(
        "/api/v1/seats/hold",
        headers={"X-Correlation-Id": "cid-seat-hold"},
        json={"bookingId": "b-exp-link", "eventId": 1, "seats": ["A1"]},
    )
    assert r.status_code == 200

    hold_spans = _exporter.get_finished_spans()
    hold_span = next(s for s in hold_spans if s.attributes.get("app.operation") == "hold_seats")
    assert hold_span.attributes.get("route.corridor") == "Western Line"
    assert any(s.attributes.get("db.system") for s in hold_spans)
    hold_trace_id = hold_span.context.trace_id

    _exporter.clear()

    expired, expired_refs = expiry_job._run_expiry_sweep()
    assert expired == 1
    assert expired_refs == [("b-exp-link", 1)]

    exp_spans = _exporter.get_finished_spans()
    job_span = next(s for s in exp_spans if s.name == "seat.expiry_job")
    assert job_span.attributes.get("app.operation") == "background_expire_holds"
    assert job_span.attributes.get("seat.expired_count") == 1
    assert len(job_span.links) == 1
    assert job_span.links[0].context.trace_id == hold_trace_id
    assert job_span.links[0].attributes.get("booking.id") == "b-exp-link"
    # SQLAlchemy UPDATE span is captured as a child of seat.expiry_job
    assert any(
        s.attributes.get("db.system") and s.context.trace_id == job_span.context.trace_id
        for s in exp_spans
    )


def test_confirm_rejected_links_to_originating_hold_and_marks_error(monkeypatch):
    monkeypatch.setattr(config, "HOLD_SECONDS", -5)
    assert client.post(
        "/api/v1/seats/hold",
        json={"bookingId": "b-confirm-exp", "eventId": 1, "seats": ["A2"]},
    ).status_code == 200
    hold_span = next(
        s for s in _exporter.get_finished_spans()
        if s.attributes.get("app.operation") == "hold_seats"
    )
    _exporter.clear()

    r = client.post(
        "/api/v1/seats/confirm",
        json={"bookingId": "b-confirm-exp", "eventId": 1, "seats": ["A2"]},
    )
    assert r.status_code == 409
    spans = _exporter.get_finished_spans()
    rej_span = next(s for s in spans if s.name == "seat.confirm_rejected")
    assert rej_span.status.status_code == StatusCode.ERROR
    assert rej_span.attributes.get("error.code") == "HOLD_EXPIRED"
    assert len(rej_span.links) == 1
    assert rej_span.links[0].context.trace_id == hold_span.context.trace_id
