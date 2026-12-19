# Distributed Tracing Reference (OpenTelemetry & Tempo)

Owned by Aaliya (`services/` OpenTelemetry instrumentation & Tempo trace model).

## End-to-End Trace Flow

`booking-service` -> `seat-service` (MySQL) -> `payment-service` (MySQL) -> `mock-gateway` -> `notification-service` (MySQL)

- **Protocol**: OTLP over HTTP (`OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318`, exported to `/v1/traces`).
- **Context Propagation**: W3C TraceContext (`traceparent`, `tracestate`) and W3C Baggage across all FastAPI servers and outgoing `httpx` clients.
- **Database Spans**: SQLAlchemy `SELECT` / `INSERT` / `UPDATE` / `DELETE` spans on `booking_db`, `seat_db`, `payment_db`, and `notification_db`.
- **Noise Reduction**: `/health` probes and ASGI `http.send` / `http.receive` micro-spans are excluded; `seat-service` background `expiry_job` suppresses DB spans during idle 5s checks and emits traces only when holds actually expire or an error occurs.

## Span Links (Asynchronous & Cross-Transaction Correlation)

1. **`seat.expiry_job` (`seat-service`)**:
   - Links back to each originating `hold_seats` trace via OpenTelemetry `Link(span_context, attributes={"booking.id": ..., "event.id": ..., "link.type": "originating_hold"})`.
2. **`seat.confirm_rejected` (`seat-service`)**:
   - When `confirm_seats` rejects a booking with `409 HOLD_EXPIRED`, links back to the originating `hold_seats` trace.
3. **`booking.pay` & `booking.refund_required` (`booking-service`)**:
   - Links back to the originating `create_booking` trace (`link.type="originating_booking"`).
   - When payment succeeds after hold expiry (`SeatConfirmRejected`), `booking.refund_required` is recorded with `StatusCode.ERROR` and `booking.outcome="REFUND_REQUIRED"`.

## Low-Cardinality Span Attributes (For Tempo Search & Grafana Drill-Down)

| Attribute | Example Values | Services |
|---|---|---|
| `service.name` | `booking-service`, `seat-service`, `payment-service`, `notification-service`, `mock-gateway` | All |
| `app.operation` | `create_booking`, `pay_booking`, `cancel_booking`, `hold_seats`, `confirm_seats`, `background_expire_holds`, `process_payment`, `gateway_charge`, `create_notification`, `refund_required` | All |
| `route.corridor` | `Western Line`, `Central Line`, `Harbour Line` | `booking-service`, `seat-service` |
| `booking.status` | `HELD`, `CONFIRMED`, `CANCELLED`, `EXPIRED` | `booking-service`, `seat-service` |
| `booking.outcome` | `CONFIRMED`, `REFUND_REQUIRED` | `booking-service` |
| `booking.refund_required` | `true` | `booking-service` |
| `payment.status` | `APPROVED`, `FAILED`, `CONFIRMED` | `payment-service`, `mock-gateway` |
| `seat.status` | `AVAILABLE`, `HELD`, `SOLD` | `seat-service` |
| `gateway.mode` | `ok`, `down`, `slow`, `flaky`, `limbo`, `mystery` | `mock-gateway` |
| `idempotent.replayed` | `true`, `false` | `booking-service`, `payment-service` |
| `error.code` | `SEAT_UNAVAILABLE`, `HOLD_EXPIRED`, `PAYMENT_GATEWAY_UNAVAILABLE`, `GATEWAY_DOWN`, `NOTIFICATION_UNAVAILABLE`, etc. | All |
| `correlation.id` | Request `X-Correlation-Id` | All |
| `booking.id` | Booking UUID | All |

## PII Redaction

Every service wraps its OTLP exporter in `PIIRedactingSpanExporter`, masking sensitive attribute keys (`email`, `customer_email`, `customerEmail`, `recipient`, `phone`, `mobile`, `password`, `token`, `authorization`, `cookie`) and any email address pattern in span attributes, span events, link attributes, or status descriptions with `[REDACTED]` before telemetry leaves the container.

## Useful Tempo TraceQL Queries

- Find `REFUND_REQUIRED` incidents: `{ span.booking.refund_required = true }`
- Find gateway failures: `{ resource.service.name = "mock-gateway" && status = error }`
- Find background expiry sweeps: `{ resource.service.name = "seat-service" && name = "seat.expiry_job" }`
- Filter by corridor: `{ span.route.corridor = "Central Line" }`
- Follow a correlation ID: `{ span.correlation.id = "<X-Correlation-Id>" }`
