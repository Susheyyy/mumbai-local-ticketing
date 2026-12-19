"""The booking flow: Booking coordinates Seat, Payment and Notification.

    create : validate -> Seat.hold -> save booking HELD                     (201)
    pay    : idempotency -> BR3 -> claim -> Payment.charge -> Seat.confirm
             -> booking CONFIRMED -> Notification (best effort)          (200)
    cancel : state check -> booking CANCELLED -> Seat.release            (200)
    expire : every HELD booking past its hold -> EXPIRED                 (200)

Business rules live in rules.py, SQL in db.py, HTTP calls in clients.py.
This file only decides the ORDER of the steps and what to undo when one fails.
"""
import json
import logging
import uuid
from datetime import timedelta

from opentelemetry.trace import Link, Status, StatusCode

from . import clients, clock, config, db, rules, tracing
from .errors import AppError, error_body
from .metrics import (
    BOOKINGS_TOTAL,
    IDEMPOTENCY_REPLAYS_TOTAL,
    PAYMENTS_TOTAL,
    REFUND_REQUIRED_AMOUNT_INR,
    REFUND_REQUIRED_TRANSACTIONS_TOTAL,
    SEAT_BOOKING_CONFLICTS_TOTAL,
)

SERVICE_NAME = "booking-service"
_CORRIDORS = {1: "western", 2: "central", 3: "harbour"}


def _corridor(event_id: int) -> str:
    return _CORRIDORS.get(event_id, "unknown")

log = logging.getLogger(SERVICE_NAME)


def _view(b: dict) -> dict:
    """The JSON shape of a booking returned by every endpoint."""
    return {
        "bookingId": b["id"],
        "eventId": b["event_id"],
        "seats": b["seats"],
        "customerEmail": b["customer_email"],
        "amount": b["amount"],
        "status": b["status"],
        "holdExpiresAt": clock.iso(b["hold_expires_at"]),
        "paymentId": b.get("payment_id"),
        "createdAt": clock.iso(b["created_at"]),
    }


def _stale_before(now):
    return now - timedelta(seconds=config.PAY_LOCK_TTL_SECONDS)


def _load(booking_id: str) -> dict:
    """Read a booking, 404 if missing. A HELD booking whose time is up is marked EXPIRED here
    (lazy expiry), so a reader never sees a HELD booking that can no longer be paid."""
    b = db.get_booking(booking_id)
    if b is None:
        raise AppError(404, "BOOKING_NOT_FOUND", f"Booking {booking_id} does not exist")
    now = clock.now()
    if b["status"] == rules.HELD and rules.is_hold_expired(b["hold_expires_at"], now):
        if db.mark_expired(booking_id, now, _stale_before(now)):
            BOOKINGS_TOTAL.labels(
                service=SERVICE_NAME,
                route_corridor=_corridor(b["event_id"]),
                status=rules.EXPIRED,
            ).inc()
            log.info("booking expired (found on read)", extra={"bookingId": booking_id})
        b = db.get_booking(booking_id)
    return b


# ---------------------------------------------------------------- create
def create_booking(event_id: int, seats: list[str], customer_email: str) -> dict:
    seats = rules.check_requested_seats(seats, config.MAX_SEATS_PER_BOOKING)
    amount = rules.booking_amount(len(seats), config.SEAT_PRICE)
    booking_id = str(uuid.uuid4())   # created here so Seat can store it with the hold
    tracing.set_span_attributes(
        **{
            "app.operation": "create_booking",
            "booking.id": booking_id,
            "event.id": event_id,
            "route.corridor": tracing.corridor_name(event_id),
            "seat.count": len(seats),
            "booking.amount_inr": float(amount),
        }
    )

    # Read the clock BEFORE Seat starts its hold: our expiry is then never later than
    # Seat's, so Booking never accepts a payment for a hold that Seat already dropped.
    started = clock.now()
    hold_expires_at = started + timedelta(seconds=config.HOLD_SECONDS)

    try:
        clients.hold_seats(booking_id, event_id, seats)
    except AppError as exc:
        if exc.status_code in (409, 422):
            SEAT_BOOKING_CONFLICTS_TOTAL.labels(
                service=SERVICE_NAME,
                route_corridor=_corridor(event_id),
                error_code=exc.code,
            ).inc()
        if exc.status_code >= 500:
            # We do not know if Seat held the seats before failing; free them to be safe.
            clients.release_seats(booking_id, event_id, seats)
        tracing.set_span_attributes(**{"error.code": exc.code})
        log.info("booking rejected: %s", exc.code, extra={"eventId": event_id, "seats": seats})
        raise

    try:
        db.insert_booking(booking_id, event_id, customer_email, amount, seats,
                          hold_expires_at, started)
    except Exception:
        # Compensation: the seats are held but we could not record the booking.
        log.exception("could not save booking; releasing seats", extra={"bookingId": booking_id})
        clients.release_seats(booking_id, event_id, seats)
        raise

    tracing.set_span_attributes(**{"booking.status": rules.HELD})
    tracing.record_booking_context(booking_id)
    BOOKINGS_TOTAL.labels(
        service=SERVICE_NAME,
        route_corridor=_corridor(event_id),
        status=rules.HELD,
    ).inc()
    log.info("booking created", extra={"bookingId": booking_id, "seats": seats,
                                       "status": rules.HELD})
    return _view(db.get_booking(booking_id))


def get_booking(booking_id: str) -> dict:
    tracing.set_span_attributes(**{"app.operation": "get_booking", "booking.id": booking_id})
    b = _load(booking_id)
    tracing.set_span_attributes(
        **{
            "event.id": b["event_id"],
            "route.corridor": tracing.corridor_name(b["event_id"]),
            "booking.status": b["status"],
        }
    )
    return _view(b)


# ------------------------------------------------------------------- pay
def pay_with_idempotency(booking_id: str, idem_key: str, path: str) -> tuple[int, dict, bool]:
    """BR4 (Booking side). Returns (status_code, body, replayed)."""
    tracing.set_span_attributes(
        **{
            "app.operation": "pay_booking",
            "booking.id": booking_id,
            "idempotent.replayed": False,
        }
    )
    req_hash = rules.request_fingerprint("POST", path, None)
    existing = db.idem_begin(idem_key, booking_id, req_hash, clock.now())
    if existing is not None:
        rules.check_idempotent_repeat(existing["request_hash"], existing["status"], req_hash)
        tracing.set_span_attributes(
            **{
                "idempotent.replayed": True,
                "http.response.status_code": existing["response_code"],
            }
        )
        IDEMPOTENCY_REPLAYS_TOTAL.labels(
            service=SERVICE_NAME,
            status=str(existing["response_code"]),
        ).inc()
        log.info("idempotent replay: returning saved response",
                 extra={"bookingId": booking_id, "idempotencyKey": idem_key,
                        "savedStatus": existing["response_code"]})
        return existing["response_code"], json.loads(existing["response_body"]), True

    try:
        body = pay(booking_id, idem_key)
    except AppError as exc:
        if rules.is_final_outcome(exc.status_code, exc.code):
            db.idem_finish(idem_key, exc.status_code,
                           json.dumps(error_body(exc.code, exc.message)), clock.now())
        else:
            db.idem_drop(idem_key)   # retryable: same key may be sent again
        raise
    except Exception:
        db.idem_drop(idem_key)
        raise
    db.idem_finish(idem_key, 200, json.dumps(body), clock.now())
    return 200, body, False


def pay(booking_id: str, idem_key: str) -> dict:
    origin_ctx = tracing.get_booking_context(booking_id)
    links = (
        [Link(origin_ctx, attributes={"booking.id": booking_id, "link.type": "originating_booking"})]
        if origin_ctx and origin_ctx.is_valid
        else []
    )
    tracer = tracing.get_tracer()
    with tracer.start_as_current_span("booking.pay", links=links) as pay_span:
        pay_span.set_attribute("app.operation", "pay_booking")
        pay_span.set_attribute("booking.id", booking_id)

        b = _load(booking_id)
        pay_span.set_attribute("event.id", b["event_id"])
        pay_span.set_attribute("route.corridor", tracing.corridor_name(b["event_id"]))
        pay_span.set_attribute("booking.amount_inr", float(b["amount"]))
        tracing.set_span_attributes(
            **{
                "event.id": b["event_id"],
                "route.corridor": tracing.corridor_name(b["event_id"]),
                "booking.amount_inr": float(b["amount"]),
                "booking.status": b["status"],
            }
        )

        now = clock.now()
        # BR3: only a HELD, unexpired booking can be paid.
        rules.check_payable(b["status"], b["hold_expires_at"], now)

        # The same check again, but atomic in the database, so two payments with
        # DIFFERENT keys for the same booking cannot both go ahead.
        if not db.claim_for_payment(booking_id, idem_key, now, _stale_before(now)):
            b = _load(booking_id)
            rules.check_payable(b["status"], b["hold_expires_at"], clock.now())
            raise AppError(409, "PAYMENT_IN_PROGRESS",
                           "Another payment for this booking is in progress")

        # Step 1: charge. On any failure the booking stays HELD and can be paid again.
        try:
            payment = clients.charge(booking_id, b["amount"], idem_key)
        except AppError as exc:
            db.release_pay_lock(booking_id, idem_key, clock.now())
            PAYMENTS_TOTAL.labels(
                service=SERVICE_NAME,
                status="FAILED",
                error_code=exc.code,
            ).inc()
            pay_span.set_attribute("error.code", exc.code)
            pay_span.set_attribute("booking.status", rules.HELD)
            log.warning("payment failed; booking stays HELD: %s", exc.code,
                        extra={"bookingId": booking_id})
            raise
        payment_id = str(payment.get("paymentId") or payment.get("id") or "") or None
        if payment_id:
            pay_span.set_attribute("payment.id", payment_id)
        log.info("payment approved", extra={"bookingId": booking_id, "paymentId": payment_id})

        # Step 2: confirm the seats (only after the money is taken).
        try:
            clients.confirm_seats(booking_id, b["event_id"], b["seats"])
        except clients.SeatConfirmRejected as rej:
            # Known gap (report section 9): the payment went through but Seat has
            # already released the hold. A real system would refund automatically.
            db.release_pay_lock(booking_id, idem_key, clock.now())
            db.mark_expired(booking_id, clock.now(), _stale_before(clock.now()))
            pay_span.set_attribute("booking.status", rules.EXPIRED)
            pay_span.set_attribute("booking.outcome", "REFUND_REQUIRED")
            pay_span.set_attribute("booking.refund_required", True)
            pay_span.set_attribute("error.code", "HOLD_EXPIRED")
            pay_span.set_attribute("seat.reject_code", rej.code)
            pay_span.set_status(Status(StatusCode.ERROR, "REFUND_REQUIRED"))
            pay_span.add_event(
                "refund_required",
                attributes={
                    "booking.id": booking_id,
                    "payment.id": payment_id or "",
                    "booking.amount_inr": float(b["amount"]),
                    "error.code": "HOLD_EXPIRED",
                },
            )
            with tracer.start_as_current_span("booking.refund_required", links=links) as rspan:
                rspan.set_attribute("app.operation", "refund_required")
                rspan.set_attribute("booking.id", booking_id)
                rspan.set_attribute("event.id", b["event_id"])
                rspan.set_attribute("route.corridor", tracing.corridor_name(b["event_id"]))
                rspan.set_attribute("booking.amount_inr", float(b["amount"]))
                rspan.set_attribute("booking.status", rules.EXPIRED)
                rspan.set_attribute("booking.outcome", "REFUND_REQUIRED")
                rspan.set_attribute("booking.refund_required", True)
                rspan.set_attribute("error.code", "HOLD_EXPIRED")
                rspan.set_attribute("seat.reject_code", rej.code)
                if payment_id:
                    rspan.set_attribute("payment.id", payment_id)
                rspan.set_status(Status(StatusCode.ERROR, "REFUND_REQUIRED"))

            corridor = _corridor(b["event_id"])
            amount_inr = float(b["amount"])
            PAYMENTS_TOTAL.labels(
                service=SERVICE_NAME,
                status="REFUND_REQUIRED",
                error_code="HOLD_EXPIRED",
            ).inc()
            BOOKINGS_TOTAL.labels(
                service=SERVICE_NAME,
                route_corridor=corridor,
                status="REFUND_REQUIRED",
            ).inc()
            REFUND_REQUIRED_TRANSACTIONS_TOTAL.labels(
                service=SERVICE_NAME,
                route_corridor=corridor,
            ).inc()
            REFUND_REQUIRED_AMOUNT_INR.labels(
                service=SERVICE_NAME,
                route_corridor=corridor,
            ).inc(amount_inr)

            log.error("REFUND_REQUIRED: paid but seats could not be confirmed (%s)", rej.code,
                      extra={"bookingId": booking_id, "paymentId": payment_id})
            raise AppError(409, "HOLD_EXPIRED",
                           f"Seats were released before confirmation; payment {payment_id} "
                           "must be refunded")
        except AppError as exc:
            # Seat is down. Booking stays HELD; a retry with the SAME key replays the
            # payment (no second charge) and tries to confirm again.
            db.release_pay_lock(booking_id, idem_key, clock.now())
            pay_span.set_attribute("error.code", exc.code)
            pay_span.set_attribute("booking.status", rules.HELD)
            log.warning("payment taken but Seat unavailable; retry with the same key",
                        extra={"bookingId": booking_id, "paymentId": payment_id})
            raise

        # Step 3: HELD -> CONFIRMED.
        if not db.mark_confirmed(booking_id, idem_key, payment_id, clock.now()):
            log.error("could not mark booking CONFIRMED after payment",
                      extra={"bookingId": booking_id, "paymentId": payment_id})
            raise AppError(409, "INVALID_STATE_CHANGE", "Booking changed while it was being paid")
        pay_span.set_attribute("booking.status", rules.CONFIRMED)
        pay_span.set_attribute("booking.outcome", rules.CONFIRMED)
        PAYMENTS_TOTAL.labels(
            service=SERVICE_NAME,
            status="SUCCESS",
            error_code="NONE",
        ).inc()
        BOOKINGS_TOTAL.labels(
            service=SERVICE_NAME,
            route_corridor=_corridor(b["event_id"]),
            status=rules.CONFIRMED,
        ).inc()
        log.info("booking confirmed", extra={"bookingId": booking_id, "status": rules.CONFIRMED})

        # Step 4: notification is best effort and cannot undo the booking.
        clients.notify(booking_id, "BOOKING_CONFIRMED",
                       f"Booking {booking_id} confirmed for seats {', '.join(b['seats'])}",
                       b["customer_email"])
        return _view(db.get_booking(booking_id))


# ---------------------------------------------------------------- cancel
def cancel(booking_id: str) -> dict:
    tracing.set_span_attributes(**{"app.operation": "cancel_booking", "booking.id": booking_id})
    b = _load(booking_id)
    tracing.set_span_attributes(
        **{
            "event.id": b["event_id"],
            "route.corridor": tracing.corridor_name(b["event_id"]),
        }
    )
    rules.ensure_transition(b["status"], rules.CANCELLED)

    now = clock.now()
    if not db.mark_cancelled(booking_id, now, _stale_before(now)):
        b = _load(booking_id)
        rules.ensure_transition(b["status"], rules.CANCELLED)   # it changed meanwhile
        raise AppError(409, "PAYMENT_IN_PROGRESS",
                       "Booking is being paid right now and cannot be cancelled")
    tracing.set_span_attributes(**{"booking.status": rules.CANCELLED})
    BOOKINGS_TOTAL.labels(
        service=SERVICE_NAME,
        route_corridor=_corridor(b["event_id"]),
        status=rules.CANCELLED,
    ).inc()
    log.info("booking cancelled", extra={"bookingId": booking_id, "status": rules.CANCELLED})

    # Booking is CANCELLED first, seats freed second: if the release call fails,
    # Seat's expiry job frees them within HOLD_SECONDS, and nobody can pay meanwhile.
    clients.release_seats(booking_id, b["event_id"], b["seats"])
    clients.notify(booking_id, "BOOKING_CANCELLED", f"Booking {booking_id} cancelled",
                   b["customer_email"])
    return _view(db.get_booking(booking_id))


# ---------------------------------------------------------------- expire
def expire_due() -> dict:
    """Mark every HELD booking whose hold time has passed as EXPIRED. Safe to run twice."""
    tracing.set_span_attributes(**{"app.operation": "expire_bookings"})
    now = clock.now()
    count = db.expire_due_bookings(now, _stale_before(now))
    tracing.set_span_attributes(
        **{
            "booking.expired_count": count,
            "booking.status": rules.EXPIRED if count else None,
        }
    )
    if count > 0:
        BOOKINGS_TOTAL.labels(
            service=SERVICE_NAME,
            route_corridor="all",
            status=rules.EXPIRED,
        ).inc(count)
    log.info("expiry run", extra={"expiredCount": count})
    return {"expiredCount": count}
