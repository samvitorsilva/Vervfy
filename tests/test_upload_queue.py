from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time

import pytest
import redis

import upload_queue


@pytest.fixture
def queue_redis(monkeypatch, tmp_path):
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("redis-server is required for upload queue integration tests")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [
            executable,
            "--port",
            str(port),
            "--bind",
            "127.0.0.1",
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = redis.Redis(
        host="127.0.0.1", port=port, decode_responses=True, socket_timeout=1
    )
    for _ in range(100):
        try:
            client.ping()
            break
        except redis.RedisError:
            time.sleep(0.02)
    else:
        process.terminate()
        process.wait(timeout=5)
        pytest.fail("local Redis did not start")

    monkeypatch.setenv("VERVFY_ENVIRONMENT", "development")
    monkeypatch.setenv("VERVFY_UPLOAD_QUEUE_REDIS_URL", f"redis://127.0.0.1:{port}/0")
    client.flushdb()
    try:
        yield client
    finally:
        client.close()
        process.terminate()
        process.wait(timeout=5)


def test_expired_worker_lease_is_requeued(queue_redis):
    upload_queue.enqueue("job-1", "user-1")

    claimed = upload_queue.dequeue(timeout=0)
    assert claimed is not None
    assert (claimed.job_id, claimed.user_id) == ("job-1", "user-1")

    queue_redis.zadd(
        upload_queue.LEASE_KEY,
        {claimed.lease_member: time.time() - 1},
    )
    recovered = upload_queue.dequeue(timeout=0)

    assert recovered is not None
    assert recovered.lease_member == claimed.lease_member
    assert (recovered.job_id, recovered.user_id) == ("job-1", "user-1")


def test_duplicate_deliveries_have_independent_leases(queue_redis):
    upload_queue.enqueue("job-1", "user-1")
    upload_queue.enqueue("job-1", "user-1")

    first = upload_queue.dequeue(timeout=0)
    second = upload_queue.dequeue(timeout=0)
    assert first is not None and second is not None
    assert first.lease_member != second.lease_member
    assert queue_redis.zcard(upload_queue.LEASE_KEY) == 2

    upload_queue.acknowledge(first)

    assert queue_redis.zscore(upload_queue.LEASE_KEY, first.lease_member) is None
    assert queue_redis.zscore(upload_queue.LEASE_KEY, second.lease_member) is not None


def test_keep_lease_renews_a_long_running_job(queue_redis, monkeypatch):
    monkeypatch.setattr(upload_queue, "LEASE_SECONDS", 0.3)
    upload_queue.enqueue("job-1", "user-1")
    message = upload_queue.dequeue(timeout=0)
    assert message is not None
    original_deadline = queue_redis.zscore(upload_queue.LEASE_KEY, message.lease_member)
    assert original_deadline is not None

    with upload_queue.keep_lease(message):
        time.sleep(0.15)

    renewed_deadline = queue_redis.zscore(upload_queue.LEASE_KEY, message.lease_member)
    assert renewed_deadline is not None
    assert renewed_deadline > original_deadline


def test_dead_letter_history_is_bounded(queue_redis, monkeypatch):
    monkeypatch.setattr(upload_queue, "DEAD_LETTER_MAX", 2)

    for number in range(3):
        upload_queue.dead_letter(
            f"job-{number}", "user-1", "Upload processing exhausted retries"
        )

    entries = queue_redis.lrange(upload_queue.DEAD_LETTER_KEY, 0, -1)
    assert len(entries) == 2
    assert [json.loads(entry)["job_id"] for entry in entries] == ["job-1", "job-2"]


def test_dequeue_surfaces_redis_failure_instead_of_reporting_empty_queue(monkeypatch):
    class BrokenQueue:
        def eval(self, *_args):
            raise redis.ConnectionError("synthetic connection failure")

        def close(self):
            pass

    monkeypatch.setattr(upload_queue, "client", lambda: BrokenQueue())
    with pytest.raises(redis.ConnectionError):
        upload_queue.dequeue(timeout=0)


def test_enqueue_surfaces_redis_failure(monkeypatch):
    class BrokenQueue:
        def rpush(self, *_args):
            raise redis.ConnectionError("synthetic write failure")

        def close(self):
            pass

    monkeypatch.setattr(upload_queue, "client", lambda: BrokenQueue())
    with pytest.raises(redis.ConnectionError):
        upload_queue.enqueue("job-1", "user-1")


def test_queue_hints_are_optional_without_redis(monkeypatch):
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("VERVFY_UPLOAD_QUEUE_REDIS_URL", raising=False)

    assert upload_queue.client() is None
    upload_queue.enqueue("job-1", "user-1")
    assert upload_queue.dequeue(timeout=0) is None
    upload_queue.dead_letter("job-1", "user-1", "synthetic failure")


def test_production_async_uploads_require_postgres_recovery_not_redis(monkeypatch):
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.delenv("VERVFY_UPLOAD_QUEUE_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("VERVFY_UPLOAD_QUEUE_DURABLE", "1")
    monkeypatch.setenv("VERVFY_UPLOAD_QUEUE_RECOVERY_READY", "1")
    monkeypatch.setenv("VERVFY_UPLOAD_WORKER_ENABLED", "1")

    upload_queue.validate_production_configuration()

    monkeypatch.setenv("VERVFY_UPLOAD_QUEUE_DURABLE", "0")
    with pytest.raises(RuntimeError, match="PostgreSQL queue migration"):
        upload_queue.validate_production_configuration()
