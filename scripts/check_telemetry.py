"""Run with python scripts/check_telemetry.py. Uses isolated registries and SQLite."""
import logging
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if len(sys.argv) == 1:
    for folder in sorted((ROOT / "services").glob("*/app/metrics.py")):
        print(folder.parents[1].name, flush=True)
        subprocess.run([sys.executable, __file__, str(folder.parents[1])], check=True)
    sys.exit()

sys.path.insert(0, sys.argv.pop())
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from app import logging_setup, metrics


class TelemetryChecks(unittest.TestCase):
    def test_nested_redaction(self):
        payload = {"data": [{"Idempotency-Key": "secret", "note": "x@example.org"}]}
        rec = logging.makeLogRecord({"msg": "body %s", "args": (payload,), "extra": payload})
        logging_setup._PIIRedactionFilter().filter(rec)
        self.assertNotIn("secret", rec.getMessage())
        self.assertNotIn("example.org", str(rec.extra))
        self.assertEqual(payload["data"][0]["Idempotency-Key"], "secret")

    def test_labels_and_exemplars(self):
        app = FastAPI()
        metrics.setup_metrics(app, "test")
        client = TestClient(app)
        tracer = TracerProvider().get_tracer("test")
        with tracer.start_as_current_span("request") as span:
            for n in range(3):
                self.assertEqual(client.request("CUSTOM", f"/missing/{n}").status_code, 404)
            self.assertTrue(span.attributes["prometheus.exemplar"])
            tid = format(span.get_span_context().trace_id, "032x")
            for metric in (metrics.HTTP_REQUESTS_TOTAL, metrics.HTTP_REQUEST_DURATION_SECONDS):
                samples = [s for family in metric.collect() for s in family.samples
                           if s.labels.get("service") == "test"]
                self.assertTrue(any(s.exemplar and s.exemplar.labels["trace_id"] == tid
                                    for s in samples))
                self.assertEqual({s.labels["route"] for s in samples}, {"unmatched"})
                self.assertEqual({s.labels["method"] for s in samples}, {"OTHER"})
        self.assertIsNone(metrics._exemplar(500, 2))

    @unittest.skipUnless(hasattr(metrics, "RefundExposure"), "booking only")
    def test_expiry_and_exposure(self):
        from app import db
        with tempfile.TemporaryDirectory() as temp:
            url = "sqlite:///" + str(Path(temp) / "test.db")
            engine = db.init_engine(url)
            now = datetime.now()
            past = now - timedelta(minutes=1)
            for n, event in enumerate([1, 1, 2, 3]):
                db.insert_booking(str(n), event, "a@example.org", 35.5, ["A1"], past, past)
            self.assertEqual(db.expire_due_by_event(now, past), {1: 2, 2: 1, 3: 1})
            self.assertEqual(db.expire_due_by_event(now, past), {})
            self.assertTrue(db.record_refund_required("0", "p1", "key", now))
            self.assertFalse(db.record_refund_required("0", "p1", "key", now))
            engine.dispose()
            engine = db.init_engine(url)
            def western():
                return metrics.REGISTRY.get_sample_value("refund_required_amount_inr",
                    {"service": "booking-service", "route_corridor": "western"})
            self.assertEqual(western(), 35.5)
            self.assertTrue(db.resolve_refund("payment:p1", now))
            self.assertFalse(db.record_refund_required("0", "p1", "key", now))
            self.assertEqual(western(), 0)
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
