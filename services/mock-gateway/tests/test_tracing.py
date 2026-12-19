"""Tracing verification tests for mock-gateway."""
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import tracing
from app.main import app, state

_exporter = InMemorySpanExporter()
tracing.add_test_exporter(_exporter)
client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_state():
    state["mode"] = "ok"
    _exporter.clear()
    yield
    state["mode"] = "ok"
    _exporter.clear()


def test_charge_extracts_traceparent_and_records_attributes():
    incoming_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    traceparent = f"00-{incoming_trace_id}-00f067aa0ba902b7-01"
    r = client.post(
        "/charge",
        headers={"traceparent": traceparent, "X-Correlation-Id": "cid-gw-1"},
        json={"bookingId": "b-gw-1", "amount": 70.0},
    )
    assert r.status_code == 200
    spans = _exporter.get_finished_spans()
    assert len(spans) == 1
    s = spans[0]
    assert f"{s.context.trace_id:032x}" == incoming_trace_id
    assert s.attributes.get("app.operation") == "gateway_charge"
    assert s.attributes.get("gateway.mode") == "ok"
    assert s.attributes.get("payment.status") == "APPROVED"


def test_down_mode_marks_error_span():
    state["mode"] = "down"
    r = client.post(
        "/charge",
        headers={"X-Correlation-Id": "cid-gw-err"},
        json={"bookingId": "b-gw-err", "amount": 35.0},
    )
    assert r.status_code == 503
    assert r.json()["correlationId"] == "cid-gw-err"
    spans = _exporter.get_finished_spans()
    assert len(spans) == 1
    s = spans[0]
    assert s.status.status_code == StatusCode.ERROR
    assert s.attributes.get("error.code") == "GATEWAY_DOWN"
