"""Notification Service - entry point.

Run:  uvicorn app.main:app --port 8004 --reload
Docs: http://localhost:8004/docs
"""
import asyncio
import os
import random
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from fastapi.exceptions import RequestValidationError
from . import config, db
from .api import router as notifications_router
from .errors import (AppError, app_error_handler, validation_error_handler,
                     unhandled_error_handler)
from .logging_setup import correlation_id_var, setup_logging
from .tracing import mark_span_error, set_span_attributes, setup_tracing
from .metrics import setup_metrics

SERVICE_NAME = "notification-service"
log = setup_logging(SERVICE_NAME)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    log.info("notification_db tables ensured")
    yield


app = FastAPI(title="Notification Service", version="1.0.0", lifespan=lifespan)
setup_metrics(app, SERVICE_NAME)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)


@app.middleware("http")
async def correlation_middleware(request: Request, call_next):
    cid = request.headers.get("X-Correlation-Id") or str(uuid.uuid4())
    correlation_id_var.set(cid)
    set_span_attributes(**{"service.name": SERVICE_NAME, "correlation.id": cid})
    log.info("request %s %s", request.method, request.url.path)
    response = await call_next(request)
    response.headers["X-Correlation-Id"] = cid
    log.info("response %s", response.status_code)
    return response


# --- Pre-planted degradation hook (hackathon fault injection) ---------------
# Notifications are best-effort for the booking flow, so slowing or failing this
# service does NOT break bookings; it only shows up as latency / warnings when
# attendees trace booking -> seat -> payment -> notification.
degradation = {
    "delay_seconds": float(os.getenv("NOTIFICATION_DELAY_SECONDS", "0")),
    "failure_rate": float(os.getenv("NOTIFICATION_FAILURE_RATE", "0")),
}


class Degradation(BaseModel):
    delay_seconds: float = 0
    failure_rate: float = 0


@app.middleware("http")
async def degradation_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/v1/notifications") and request.method == "POST":
        if degradation["delay_seconds"] > 0:
            set_span_attributes(**{"notification.injected_delay_seconds": degradation["delay_seconds"]})
            await asyncio.sleep(degradation["delay_seconds"])
        if random.random() < degradation["failure_rate"]:
            mark_span_error("NOTIFICATION_UNAVAILABLE", 503, "Notification provider temporarily unavailable")
            return JSONResponse(
                status_code=503,
                content={"code": "NOTIFICATION_UNAVAILABLE",
                         "message": "Notification provider temporarily unavailable",
                         "correlationId": request.headers.get("X-Correlation-Id", "-")},
            )
    return await call_next(request)


@app.post("/admin/degrade", tags=["admin"])
def set_degradation(body: Degradation):
    """Toggle notification delay / 503s at runtime, e.g.
    curl -X POST localhost:8004/admin/degrade -H 'Content-Type: application/json' -d '{"delay_seconds":3,"failure_rate":0.3}'
    """
    degradation["delay_seconds"] = max(0.0, body.delay_seconds)
    degradation["failure_rate"] = min(1.0, max(0.0, body.failure_rate))
    return degradation


@app.get("/health", tags=["health"])
def health():
    return {"status": "UP", "service": SERVICE_NAME}


app.include_router(notifications_router)
setup_tracing(app, SERVICE_NAME)
