"""Prometheus metrics & OpenMetrics /metrics endpoint with trace_id exemplars.

Metric contract:
- http_requests_total (Counter): service, method, route, status
- http_request_duration_seconds (Histogram + trace_id exemplar): service, method, route
- bookings_total (Counter): service, route_corridor, status
- payments_total (Counter): service, status, error_code
- seat_booking_conflicts_total (Counter): service, route_corridor, error_code
- idempotency_replays_total (Counter): service, status
- refund_required_transactions_total (Counter): service, route_corridor
- refund_required_amount_inr (Gauge): service, route_corridor

Never use bookingId, customerEmail, seat_no, idem_key, or trace_id as labels.
"""
import time
from fastapi import FastAPI, Request, Response
from prometheus_client import Counter, Gauge, Histogram, REGISTRY
from prometheus_client.openmetrics.exposition import (
    CONTENT_TYPE_LATEST as OPENMETRICS_CONTENT_TYPE,
    generate_latest as generate_openmetrics,
)

try:
    from .logging_setup import get_current_trace_id
except ImportError:
    def get_current_trace_id() -> str | None:
        return None


HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["service", "method", "route", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["service", "method", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

BOOKINGS_TOTAL = Counter(
    "bookings_total",
    "Total bookings by outcome status",
    ["service", "route_corridor", "status"],
)

PAYMENTS_TOTAL = Counter(
    "payments_total",
    "Total payment attempts by status and error_code",
    ["service", "status", "error_code"],
)

SEAT_BOOKING_CONFLICTS_TOTAL = Counter(
    "seat_booking_conflicts_total",
    "Total seat booking conflicts (409/422)",
    ["service", "route_corridor", "error_code"],
)

IDEMPOTENCY_REPLAYS_TOTAL = Counter(
    "idempotency_replays_total",
    "Total idempotent request replays",
    ["service", "status"],
)

REFUND_REQUIRED_TRANSACTIONS_TOTAL = Counter(
    "refund_required_transactions_total",
    "Total transactions entering REFUND_REQUIRED state",
    ["service", "route_corridor"],
)

REFUND_REQUIRED_AMOUNT_INR = Gauge(
    "refund_required_amount_inr",
    "Current total outstanding INR amount at risk in REFUND_REQUIRED state",
    ["service", "route_corridor"],
)


def _get_route_template(request: Request) -> str:
    route = request.scope.get("route")
    if route and hasattr(route, "path"):
        return route.path
    return request.url.path


def setup_metrics(app: FastAPI, service_name: str) -> None:
    """Attach HTTP RED middleware and /metrics (OpenMetrics) endpoint."""

    @app.middleware("http")
    async def prometheus_middleware(request: Request, call_next):
        if request.url.path == "/metrics":
            return await call_next(request)

        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            duration = time.perf_counter() - start
            route = _get_route_template(request)
            method = request.method
            tid = get_current_trace_id()
            exemplar = {"trace_id": tid} if tid else None

            HTTP_REQUESTS_TOTAL.labels(
                service=service_name,
                method=method,
                route=route,
                status=str(status_code),
            ).inc(exemplar=exemplar)

            HTTP_REQUEST_DURATION_SECONDS.labels(
                service=service_name,
                method=method,
                route=route,
            ).observe(duration, exemplar=exemplar)

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(
            content=generate_openmetrics(REGISTRY),
            media_type=OPENMETRICS_CONTENT_TYPE,
        )
