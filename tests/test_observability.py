import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import redis
from sqlalchemy.exc import OperationalError

import server
from observability import (
    JsonLogFormatter,
    RequestTelemetryMiddleware,
    database_pool_snapshot,
)
from scripts import upload_worker


def test_json_formatter_emits_allowlisted_fields_only():
    record = logging.LogRecord(
        "vervfy.http",
        logging.INFO,
        __file__,
        1,
        "HTTP request completed",
        (),
        None,
    )
    record.event = "http_request_completed"
    record.route = "/api/tracks/{track_id}"
    record.user_id = "must-not-be-serialized"

    formatted = json.loads(JsonLogFormatter().format(record))

    assert formatted["event"] == "http_request_completed"
    assert formatted["route"] == "/api/tracks/{track_id}"
    assert "user_id" not in formatted


def test_request_telemetry_uses_route_template_and_returns_request_id(caplog):
    async def app(scope, receive, send):
        scope["route"] = SimpleNamespace(path="/api/tracks/{track_id}")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-request-id", b"client-supplied")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = RequestTelemetryMiddleware(app)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/tracks/private-track",
        "query_string": b"token=private",
        "headers": [],
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    with caplog.at_level(logging.INFO, logger="vervfy.http"):
        asyncio.run(middleware(scope, receive, send))

    headers = dict(messages[0]["headers"])
    request_id = headers[b"x-request-id"].decode()
    record = next(
        record
        for record in caplog.records
        if record.name == "vervfy.http" and record.event == "http_request_completed"
    )
    assert request_id == scope["state"]["request_id"]
    assert len(request_id) == 32
    assert record.route == "/api/tracks/{track_id}"
    assert record.status_code == 200
    assert record.duration_ms >= 0
    assert "private-track" not in record.getMessage()
    assert "token=private" not in record.getMessage()


def test_database_pool_snapshot_reports_supported_counters():
    pool = SimpleNamespace(
        size=lambda: 5,
        checkedout=lambda: 2,
        overflow=lambda: 1,
    )

    assert database_pool_snapshot(SimpleNamespace(pool=pool)) == {
        "database_pool_size": 5,
        "database_pool_checked_out": 2,
        "database_pool_overflow": 1,
    }


def test_readiness_returns_service_unavailable_when_database_fails(caplog):
    with (
        patch.object(server, "is_production", False),
        patch.object(
            server.engine,
            "connect",
            side_effect=OperationalError("SELECT 1", {}, RuntimeError("offline")),
        ),
        caplog.at_level(logging.WARNING, logger="vervfy"),
    ):
        response = server.readyz()

    assert response.status_code == 503
    assert response.body == b'{"ok":false}'
    assert any(
        record.event == "readiness_failed" and record.component == "database"
        for record in caplog.records
        if record.name == "vervfy"
    )


def test_readiness_passes_with_database_and_verified_storage(monkeypatch, caplog):
    connection = MagicMock()
    monkeypatch.setattr(
        server.app.state, "supabase_storage_status", "verified", raising=False
    )
    with (
        patch.object(server, "is_production", True),
        patch.object(server.engine, "connect", return_value=connection),
        patch.object(server.request_throttle, "check_backend") as check_backend,
        caplog.at_level(logging.INFO, logger="vervfy"),
    ):
        response = server.readyz()

    assert response.status_code == 200
    assert response.body == b'{"ok":true}'
    check_backend.assert_called_once_with()
    assert any(
        record.event == "readiness_passed"
        for record in caplog.records
        if record.name == "vervfy"
    )


def test_readiness_fails_when_production_redis_is_unavailable_and_recovers(
    monkeypatch, caplog
):
    connection = MagicMock()
    monkeypatch.setattr(
        server.app.state, "supabase_storage_status", "verified", raising=False
    )
    with (
        patch.object(server, "is_production", True),
        patch.object(server.engine, "connect", return_value=connection),
        patch.object(
            server.request_throttle,
            "check_backend",
            side_effect=[
                server.auth.RateLimitBackendUnavailable("private Redis detail"),
                None,
            ],
        ) as check_backend,
        caplog.at_level(logging.WARNING, logger="vervfy"),
    ):
        unavailable = server.readyz()
        recovered = server.readyz()

    assert unavailable.status_code == 503
    assert unavailable.body == b'{"ok":false}'
    assert recovered.status_code == 200
    assert recovered.body == b'{"ok":true}'
    assert check_backend.call_count == 2
    failed = next(
        record
        for record in caplog.records
        if record.name == "vervfy"
        and record.event == "readiness_failed"
        and record.component == "redis"
    )
    assert failed.error_type == "RateLimitBackendUnavailable"
    assert "private Redis detail" not in caplog.text


def test_rate_limit_backend_probe_fails_closed_and_recovers(monkeypatch):
    class RedisProbe:
        def __init__(self):
            self.outcomes = [redis.ConnectionError("offline"), True]

        def ping(self):
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    probe = RedisProbe()
    with patch.object(server.auth.redis.Redis, "from_url", return_value=probe):
        throttle = server.auth.RequestThrottle("redis://localhost/0")

    with pytest.raises(server.auth.RateLimitBackendUnavailable):
        throttle.check_backend()
    throttle.check_backend()


def test_rate_limit_counter_does_not_fall_back_to_process_local_redis_outage():
    class BrokenRedis:
        def eval(self, *_args):
            raise redis.ConnectionError("offline")

    throttle = server.auth.RequestThrottle()
    throttle._redis = BrokenRedis()

    with pytest.raises(server.auth.RateLimitBackendUnavailable):
        throttle.allow("login:client", 5, 60)

    assert throttle._local == {}


def test_rate_limit_backend_exception_is_explicit_503():
    request = SimpleNamespace(state=SimpleNamespace(request_id="request-id"))
    error = server.auth.RateLimitBackendUnavailable("private Redis detail")

    response = asyncio.run(server.rate_limit_backend_error_response(request, error))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert b"private Redis detail" not in response.body


def test_readiness_fails_closed_for_degraded_production_storage(monkeypatch, caplog):
    connection = MagicMock()
    monkeypatch.setattr(
        server.app.state, "supabase_storage_status", "degraded", raising=False
    )
    with (
        patch.object(server, "is_production", True),
        patch.object(server.engine, "connect", return_value=connection),
        patch.object(server.request_throttle, "check_backend"),
        caplog.at_level(logging.WARNING, logger="vervfy"),
    ):
        response = server.readyz()

    assert response.status_code == 503
    assert response.body == b'{"ok":false}'
    assert any(
        record.event == "readiness_failed"
        and record.component == "storage"
        and record.storage_status == "degraded"
        for record in caplog.records
        if record.name == "vervfy"
    )


def test_storage_failure_is_logged_with_operation_without_provider_details(caplog):
    with (
        patch.object(
            server.audio_store,
            "_signed_lease",
            side_effect=server.audio_store.StorageError(
                "synthetic provider failure"
            ),
        ),
        caplog.at_level(logging.WARNING, logger="vervfy.audio_store"),
    ):
        try:
            server.audio_store.create_signed_url("private/object")
        except server.audio_store.StorageError:
            pass
        else:
            raise AssertionError("expected storage failure")

    record = next(
        record
        for record in caplog.records
        if record.name == "vervfy.audio_store"
        and record.event == "storage_operation_failed"
    )
    assert record.operation == "create_signed_url"
    assert record.error_type == "StorageError"
    assert "synthetic provider failure" not in record.getMessage()


def test_upload_worker_does_not_log_database_lease_tokens(caplog):
    claim = SimpleNamespace(
        job_id="job-123",
        status="processing",
        lease_token="lease-secret",
        processing_token="processing-secret",
    )

    with caplog.at_level(logging.INFO, logger="vervfy.upload_worker"):
        upload_worker._log_claim(claim)

    record = next(
        record
        for record in caplog.records
        if record.name == "vervfy.upload_worker"
        and record.event == "upload_job_claimed"
    )
    assert record.job_id == "job-123"
    assert record.status == "processing"
    assert "lease-secret" not in caplog.text
    assert "processing-secret" not in caplog.text


def test_worker_heartbeat_reports_poll_and_pool_health(caplog):
    with (
        patch.object(
            upload_worker.upload_queue,
            "worker_database_pool_snapshot",
            return_value={"database_pool_checked_out": 1},
        ),
        caplog.at_level(logging.INFO, logger="vervfy.upload_worker"),
    ):
        upload_worker._log_heartbeat(
            "polling",
            jobs_completed=3,
            poll_errors=1,
        )

    record = next(
        record
        for record in caplog.records
        if record.name == "vervfy.upload_worker"
        and record.event == "upload_worker_heartbeat"
    )
    assert record.worker_state == "polling"
    assert record.jobs_completed == 3
    assert record.poll_errors == 1
    assert record.database_pool_checked_out == 1
