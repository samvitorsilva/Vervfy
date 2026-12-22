"""Low-cost structured logging and request telemetry for API and worker processes."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any

_STRUCTURED_FIELDS = (
    "event",
    "request_id",
    "method",
    "route",
    "status_code",
    "duration_ms",
    "error_type",
    "component",
    "operation",
    "storage_kind",
    "storage_status",
    "worker_state",
    "concurrency",
    "queue_backend",
    "redis_wakeup",
    "jobs_completed",
    "poll_errors",
    "database_pool_size",
    "database_pool_checked_out",
    "database_pool_overflow",
)


class JsonLogFormatter(logging.Formatter):
    """Emit stable JSON fields without serializing arbitrary LogRecord extras."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in _STRUCTURED_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info and record.exc_info[0]:
            payload["exception_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def configure_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    level = logging.getLevelName(level_name)
    if not isinstance(level, int):
        raise ValueError("LOG_LEVEL must be a standard logging level")  # noqa: TRY004 - invalid configuration value

    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for handler in root.handlers:
        handler.setFormatter(JsonLogFormatter())


def database_pool_snapshot(engine: Any) -> dict[str, int]:
    """Return bounded pool counters when the configured SQLAlchemy pool exposes them."""
    pool = engine.pool
    snapshot: dict[str, int] = {}
    for field, method_name in (
        ("database_pool_size", "size"),
        ("database_pool_checked_out", "checkedout"),
        ("database_pool_overflow", "overflow"),
    ):
        method = getattr(pool, method_name, None)
        if not callable(method):
            continue
        try:
            snapshot[field] = int(method())
        except NotImplementedError:
            continue
    return snapshot


class RequestTelemetryMiddleware:
    """Log request outcomes using route templates, never raw URLs or query strings."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex
        state = scope.setdefault("state", {})
        if state is None:
            state = {}
            scope["state"] = state
        state["request_id"] = request_id
        started = time.perf_counter()
        status_code = 500
        error_type = None

        async def send_with_request_id(message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            error_type = type(exc).__name__
            raise
        finally:
            route = getattr(scope.get("route"), "path", "unmatched")
            logger = logging.getLogger("vervfy.http")
            logger.log(
                logging.WARNING if status_code >= 500 else logging.INFO,
                "HTTP request completed",
                extra={
                    "event": "http_request_completed",
                    "request_id": request_id,
                    "method": scope.get("method", "UNKNOWN"),
                    "route": route,
                    "status_code": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "error_type": error_type,
                },
            )
