"""BR2 background job: every EXPIRY_INTERVAL_SECONDS, release holds whose time has passed.

The sweep is one UPDATE that only matches expired HELD rows (db.expire_holds), so it never
touches a SOLD seat and running it twice, or in several worker processes at once, is harmless.
"""
import asyncio
import logging

from opentelemetry import context as otel_context
from opentelemetry.trace import Link, SpanKind, Status, StatusCode

from . import config, db, rules, tracing
from prometheus_client import Counter

log = logging.getLogger("seat-service")


SEAT_HOLDS_EXPIRED = Counter(
    "seat_holds_expired_total", "Expired seat rows released by the background sweep"
)


def _run_expiry_sweep() -> tuple[int, list[tuple[str, int]]]:
    """Peek for expired holds without emitting idle poll spans; trace only real sweeps."""
    token = tracing.suppress_db_spans()
    try:
        expired_refs = db.peek_expired_hold_bookings(rules._now())
    finally:
        otel_context.detach(token)

    if not expired_refs:
        return 0, []

    links = []
    for bid, eid in expired_refs:
        hold_ctx = tracing.get_hold_context(bid)
        if hold_ctx and hold_ctx.is_valid:
            links.append(
                Link(
                    hold_ctx,
                    attributes={
                        "booking.id": bid,
                        "event.id": eid,
                        "link.type": "originating_hold",
                    },
                )
            )

    tracer = tracing.get_tracer()
    with tracer.start_as_current_span("seat.expiry_job", kind=SpanKind.INTERNAL, links=links) as span:
        span.set_attribute("service.name", "seat-service")
        span.set_attribute("app.operation", "background_expire_holds")
        span.set_attribute("booking.status", "EXPIRED")
        span.set_attribute("seat.status", "AVAILABLE")
        span.set_attribute("booking.expired_bookings_count", len(expired_refs))

        expired = db.expire_holds(rules._now())
        span.set_attribute("seat.expired_count", expired)
        if expired:
            span.add_event(
                "holds_expired",
                attributes={
                    "seat.expired_count": expired,
                    "booking.ids": ",".join(bid for bid, _ in expired_refs[:20]),
                },
            )
        return expired, expired_refs


async def run_forever() -> None:
    while True:
        try:
            # the DB call blocks, so run it in a worker thread and keep the event loop free
            expired, _ = await asyncio.to_thread(_run_expiry_sweep)
            if expired:
                SEAT_HOLDS_EXPIRED.inc(expired)
                log.info("expiry job released %s expired hold(s)", expired)
        except Exception as exc:  # a DB outage must not kill the job; try again next round
            tracer = tracing.get_tracer()
            with tracer.start_as_current_span("seat.expiry_job", kind=SpanKind.INTERNAL) as span:
                span.set_attribute("service.name", "seat-service")
                span.set_attribute("app.operation", "background_expire_holds")
                span.set_attribute("error.code", "EXPIRY_JOB_ERROR")
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            log.exception("expiry job failed; retrying in %ss", config.EXPIRY_INTERVAL_SECONDS)
        await asyncio.sleep(config.EXPIRY_INTERVAL_SECONDS)
