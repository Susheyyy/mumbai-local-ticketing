"""Tracing verification tests for notification-service."""
import uuid

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import db, tracing
from app.main import app

_exporter = InMemorySpanExporter()
tracing.add_test_exporter(_exporter)


@pytest.fixture(autouse=True)
def notif_sqlite(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_local = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", session_local)
    db.init_db()
    _exporter.clear()
    yield
    _exporter.clear()
    engine.dispose()


def test_notification_extracts_traceparent_and_captures_db_spans():
    incoming_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    traceparent = f"00-{incoming_trace_id}-00f067aa0ba902b7-01"
    booking_id = f"b-notif-{uuid.uuid4()}"

    with TestClient(app) as client:
        _exporter.clear()
        r = client.post(
            "/api/v1/notifications",
            headers={"traceparent": traceparent, "X-Correlation-Id": "cid-notif-1"},
            json={
                "bookingId": booking_id,
                "type": "BOOKING_CONFIRMED",
                "message": "Confirmed for user@example.com",
            },
        )
        assert r.status_code == 201

    spans = _exporter.get_finished_spans()
    assert spans
    assert all(f"{s.context.trace_id:032x}" == incoming_trace_id for s in spans)
    assert any(s.attributes.get("app.operation") == "create_notification" for s in spans)
    assert any(s.attributes.get("db.system") for s in spans)
    for s in spans:
        assert "user@example.com" not in str(dict(s.attributes or {}))
