from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import redis

import server


def test_redis_publish_failure_keeps_durable_job_pending(caplog):
    job = SimpleNamespace(status="pending", error=None)
    session = Mock()
    session.scalar.return_value = "user-1"
    session.get.return_value = job
    with (
        patch.object(server.storage_lifecycle, "require_storage_writes_enabled"),
        patch.object(
            server.storage_lifecycle, "upload_file", return_value="staged/audio"
        ),
        patch.object(server, "tenant_session", return_value=nullcontext(session)),
        patch.object(
            server.upload_queue,
            "enqueue",
            side_effect=redis.ConnectionError("synthetic Redis write failure"),
        ),
    ):
        server._queue_staged_upload(
            "job-1", "user-1", "Song.mp3", "/tmp/synthetic-audio"
        )

    assert job.status == "pending"
    assert job.error is None
    assert "PostgreSQL will recover it" in caplog.text


def test_async_upload_staging_does_not_depend_on_redis_readiness(caplog):
    session = Mock()
    session.scalar.return_value = "user-1"
    with (
        patch.object(server.storage_lifecycle, "require_storage_writes_enabled"),
        patch.object(
            server.storage_lifecycle, "upload_file", return_value="staged/audio"
        ) as upload_file,
        patch.object(server, "tenant_session", return_value=nullcontext(session)),
        patch.object(
            server.upload_queue,
            "enqueue",
            side_effect=redis.ConnectionError("synthetic Redis loss"),
        ),
    ):
        server._queue_staged_upload(
            "job-1", "user-1", "Song.mp3", "/tmp/synthetic-audio"
        )

    upload_file.assert_called_once()
