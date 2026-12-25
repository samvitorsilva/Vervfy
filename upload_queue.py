"""PostgreSQL-backed queue operations and optional Redis wake-up hints."""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from threading import Event, Thread
from uuid import UUID, uuid4

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from observability import database_pool_snapshot
from runtime_environment import runtime_environment

QUEUE_KEY = "vervfy:upload-jobs"
LEASE_KEY = "vervfy:upload-jobs:leases"
DEAD_LETTER_KEY = "vervfy:upload-jobs:dead"
DEAD_LETTER_MAX = 1_000
LEASE_SECONDS = 90
log = logging.getLogger("vervfy.upload_queue")


def _assert_jobs_available(connection) -> None:
    bind = connection.get_bind() if hasattr(connection, "get_bind") else connection
    if bind.dialect.name == "postgresql":
        connection.execute(
            text("SELECT vervfy_storage.assert_upload_jobs_available()")
        )


@dataclass(frozen=True)
class QueueMessage:
    job_id: str
    user_id: str
    lease_member: str


@dataclass(frozen=True)
class UploadJobClaim:
    job_id: str
    user_id: str
    lease_token: UUID
    processing_token: UUID | None
    status: str


@dataclass(frozen=True)
class UploadJobSnapshot:
    job_id: str
    user_id: str
    filename: str
    storage_path: str | None
    track_id: str | None
    status: str
    error: str | None
    attempts: int
    artwork_attempts: int
    processing_token: UUID | None
    queue_lease_token: UUID | None
    queue_lease_expires_at: float | None
    retry_not_before: float | None
    cover_data: bytes | None


_CLAIM_SCRIPT = """
local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1], 'LIMIT', 0, 100)
for _, task in ipairs(expired) do
  redis.call('ZREM', KEYS[2], task)
  redis.call('RPUSH', KEYS[1], task)
end
local task = redis.call('LPOP', KEYS[1])
if task then redis.call('ZADD', KEYS[2], ARGV[2], task) end
return task
"""

_RENEW_SCRIPT = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  return redis.call('ZADD', KEYS[1], 'XX', ARGV[2], ARGV[1])
end
return 0
"""


def client() -> redis.Redis | None:
    url = os.environ.get("VERVFY_UPLOAD_QUEUE_REDIS_URL")
    if not url:
        url = os.environ.get("REDIS_URL")
    if not url:
        return None
    try:
        connection = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
            retry=Retry(NoBackoff(), 0),
        )
        # URL query parameters override kwargs in redis-py. Reject overrides that
        # would remove the bounds; never issue a command before this validation.
        options = connection.connection_pool.connection_kwargs
        if any(
            not isinstance(options.get(name), (int, float))
            or not 0 < options[name] <= 5
            for name in ("socket_connect_timeout", "socket_timeout")
        ) or not isinstance(options.get("retry"), Retry):
            connection.close()
            raise RuntimeError("Upload queue URL overrides bounded timeouts")
        return connection
    except (ValueError, TypeError):
        raise RuntimeError("Upload queue configuration is invalid") from None


def validate_production_configuration() -> None:
    if runtime_environment() != "production":
        return
    missing = []
    if os.environ.get("VERVFY_UPLOAD_QUEUE_DURABLE") != "1":
        missing.append("VERVFY_UPLOAD_QUEUE_DURABLE=1")
    if os.environ.get("VERVFY_UPLOAD_QUEUE_RECOVERY_READY") != "1":
        missing.append("VERVFY_UPLOAD_QUEUE_RECOVERY_READY=1")
    if os.environ.get("VERVFY_UPLOAD_WORKER_ENABLED") != "1":
        missing.append("VERVFY_UPLOAD_WORKER_ENABLED=1")
    if missing:
        raise RuntimeError(
            "Production asynchronous uploads require the PostgreSQL queue "
            "migration, recovery checks, and an enabled worker; verify "
            + ", ".join(missing)
        )


def create_upload_job(
    session,
    job_id: str,
    filename: str,
    storage_path: str,
    created_at: float,
) -> str:
    _assert_jobs_available(session)
    result = session.execute(
        text("""
            SELECT vervfy_storage.create_upload_job(
                :job_id,:filename,:storage_path,:created_at
            )
        """),
        {
            "job_id": job_id,
            "filename": filename,
            "storage_path": storage_path,
            "created_at": created_at,
        },
    ).scalar_one()
    if result != job_id:
        raise RuntimeError("Upload job creation was not confirmed")
    return result


def get_upload_job_status(session, job_id: str):
    _assert_jobs_available(session)
    return session.execute(
        text("""
            SELECT id,status,error,attempts,track_id
            FROM vervfy_storage.get_upload_job_status(:job_id)
        """),
        {"job_id": job_id},
    ).mappings().first()


def get_claimed_upload_job(
    session, claim: UploadJobClaim
) -> UploadJobSnapshot | None:
    _assert_jobs_available(session)
    row = session.execute(
        text("""
            SELECT *
            FROM vervfy_storage.get_claimed_upload_job(
                :job_id,:user_id,:lease_token,:processing_token,:expected_status
            )
        """),
        {
            "job_id": claim.job_id,
            "user_id": claim.user_id,
            "lease_token": claim.lease_token,
            "processing_token": claim.processing_token,
            "expected_status": claim.status,
        },
    ).mappings().first()
    if row is None:
        return None
    return UploadJobSnapshot(
        job_id=row["job_id"],
        user_id=row["user_id"],
        filename=row["filename"],
        storage_path=row["storage_path"],
        track_id=row["track_id"],
        status=row["status"],
        error=row["error"],
        attempts=row["attempts"],
        artwork_attempts=row["artwork_attempts"],
        processing_token=row["processing_token"],
        queue_lease_token=row["queue_lease_token"],
        queue_lease_expires_at=row["queue_lease_expires_at"],
        retry_not_before=row["retry_not_before"],
        cover_data=bytes(row["cover_data"]) if row["cover_data"] is not None else None,
    )


def validate_upload_job_claim(session, claim: UploadJobClaim) -> bool:
    _assert_jobs_available(session)
    return bool(
        session.execute(
            text("""
                SELECT vervfy_storage.validate_upload_job_claim(
                    :job_id,:user_id,:lease_token,:processing_token
                )
            """),
            {
                "job_id": claim.job_id,
                "user_id": claim.user_id,
                "lease_token": claim.lease_token,
                "processing_token": claim.processing_token,
            },
        ).scalar_one()
    )


def complete_upload_job(
    session,
    claim: UploadJobClaim,
    track_id: str,
    artwork_fence: UUID | None,
) -> bool:
    _assert_jobs_available(session)
    return bool(
        session.execute(
            text("""
                SELECT vervfy_storage.complete_upload_job(
                    :job_id,:user_id,:lease_token,:processing_token,
                    :track_id,:artwork_fence
                )
            """),
            {
                "job_id": claim.job_id,
                "user_id": claim.user_id,
                "lease_token": claim.lease_token,
                "processing_token": claim.processing_token,
                "track_id": track_id,
                "artwork_fence": artwork_fence,
            },
        ).scalar_one()
    )


def set_upload_job_artwork_error(
    session,
    claim: UploadJobClaim,
    track_id: str,
    error_code: str,
) -> bool:
    _assert_jobs_available(session)
    return bool(
        session.execute(
            text("""
                SELECT vervfy_storage.set_upload_job_artwork_error(
                    :job_id,:user_id,:lease_token,:processing_token,
                    :track_id,:error_code
                )
            """),
            {
                "job_id": claim.job_id,
                "user_id": claim.user_id,
                "lease_token": claim.lease_token,
                "processing_token": claim.processing_token,
                "track_id": track_id,
                "error_code": error_code,
            },
        ).scalar_one()
    )


def finish_upload_job_artwork(
    session,
    claim: UploadJobClaim,
    track_id: str,
    cover_data: bytes,
) -> bool:
    _assert_jobs_available(session)
    return bool(
        session.execute(
            text("""
                SELECT vervfy_storage.finish_upload_job_artwork(
                    :job_id,:user_id,:lease_token,:processing_token,
                    :track_id,:cover_data
                )
            """),
            {
                "job_id": claim.job_id,
                "user_id": claim.user_id,
                "lease_token": claim.lease_token,
                "processing_token": claim.processing_token,
                "track_id": track_id,
                "cover_data": cover_data,
            },
        ).scalar_one()
    )


def record_upload_job_failure(
    session, claim: UploadJobClaim, max_attempts: int
) -> str:
    _assert_jobs_available(session)
    return session.execute(
        text("""
            SELECT vervfy_storage.record_upload_job_failure(
                :job_id,:user_id,:lease_token,:processing_token,:max_attempts
            )
        """),
        {
            "job_id": claim.job_id,
            "user_id": claim.user_id,
            "lease_token": claim.lease_token,
            "processing_token": claim.processing_token,
            "max_attempts": max_attempts,
        },
    ).scalar_one()


def _worker_database_url() -> URL:
    raw_url = os.environ.get("VERVFY_UPLOAD_WORKER_DATABASE_URL", "").strip()
    if not raw_url:
        raise RuntimeError("VERVFY_UPLOAD_WORKER_DATABASE_URL is required")
    try:
        worker_url = make_url(raw_url)
        application_url = make_url(os.environ.get("DATABASE_URL", ""))
    except (ArgumentError, TypeError, ValueError):
        raise RuntimeError("Upload worker database configuration is invalid") from None
    if worker_url.drivername == "postgresql":
        worker_url = worker_url.set(drivername="postgresql+psycopg")
    if application_url.drivername == "postgresql":
        application_url = application_url.set(drivername="postgresql+psycopg")
    if (
        worker_url.drivername != "postgresql+psycopg"
        or worker_url.username != "storage_cleanup_worker"
        or worker_url.host != application_url.host
        or worker_url.port != application_url.port
        or worker_url.database != application_url.database
        or worker_url.username == application_url.username
    ):
        raise RuntimeError(
            "Upload worker database must use the dedicated storage_cleanup_worker "
            "login on the application's PostgreSQL database"
        )
    query = dict(worker_url.query)
    query["connect_timeout"] = "5"
    if runtime_environment() == "production":
        query.update(sslmode="verify-full", gssencmode="disable")
        query.setdefault("sslrootcert", "system")
    return worker_url.set(query=query)


def validate_worker_database_configuration() -> None:
    _worker_database_url()


@lru_cache(maxsize=1)
def _worker_database_engine():
    url = _worker_database_url()
    connect_args = (
        {"prepare_threshold": None} if url.drivername == "postgresql+psycopg" else {}
    )
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=0,
        pool_timeout=5,
        hide_parameters=True,
        connect_args=connect_args,
    )


def worker_session_factory():
    """Create sessions using the dedicated storage_cleanup_worker login."""
    validate_worker_database_configuration()
    return sessionmaker(
        bind=_worker_database_engine(),
        autoflush=False,
        expire_on_commit=False,
    )


def ping_worker_database() -> None:
    with _worker_database_engine().connect() as connection:
        connection.execute(text("SELECT 1"))


def worker_database_pool_snapshot() -> dict[str, int]:
    if _worker_database_engine.cache_info().currsize == 0:
        return {}
    return database_pool_snapshot(_worker_database_engine())


def claim_next(lease_seconds: int = LEASE_SECONDS, max_attempts: int = 3):
    with _worker_database_engine().begin() as connection:
        _assert_jobs_available(connection)
        row = (
            connection.execute(
                text("""
                SELECT job_id,user_id,lease_token,processing_token,status
                FROM vervfy_storage.claim_upload_job(
                    :lease_seconds,:max_attempts
                )
            """),
                {"lease_seconds": lease_seconds, "max_attempts": max_attempts},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return UploadJobClaim(
        job_id=row["job_id"],
        user_id=row["user_id"],
        lease_token=row["lease_token"],
        processing_token=row["processing_token"],
        status=row["status"],
    )


def renew_claim(claim: UploadJobClaim, lease_seconds: int = LEASE_SECONDS) -> bool:
    with _worker_database_engine().begin() as connection:
        _assert_jobs_available(connection)
        return bool(
            connection.execute(
                text("""
                    SELECT vervfy_storage.renew_upload_job_lease(
                        :job_id,:user_id,:lease_token,:lease_seconds
                    )
                """),
                {
                    "job_id": claim.job_id,
                    "user_id": claim.user_id,
                    "lease_token": claim.lease_token,
                    "lease_seconds": lease_seconds,
                },
            ).scalar_one()
        )


def release_claim(claim: UploadJobClaim) -> bool:
    with _worker_database_engine().begin() as connection:
        _assert_jobs_available(connection)
        return bool(
            connection.execute(
                text("""
                    SELECT vervfy_storage.release_upload_job_lease(
                        :job_id,:user_id,:lease_token
                    )
                """),
                {
                    "job_id": claim.job_id,
                    "user_id": claim.user_id,
                    "lease_token": claim.lease_token,
                },
            ).scalar_one()
        )


class LeaseLost(RuntimeError):
    """Raised when this worker can no longer prove ownership of a job."""


class LeaseGuard:
    def __init__(self) -> None:
        self._lost = Event()

    def lose(self) -> None:
        self._lost.set()

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def check(self) -> None:
        if self.lost:
            raise LeaseLost("PostgreSQL upload lease was lost")


@contextmanager
def keep_database_lease(claim: UploadJobClaim) -> Iterator[LeaseGuard]:
    """Renew the PostgreSQL claim and fail closed if ownership is uncertain."""
    stopped = Event()
    guard = LeaseGuard()

    def renew_loop() -> None:
        while not stopped.wait(LEASE_SECONDS / 3):
            try:
                if not renew_claim(claim):
                    log.error(
                        "PostgreSQL upload claim is no longer owned for job %s",
                        claim.job_id,
                    )
                    guard.lose()
                    return
            except Exception:
                log.exception(
                    "could not renew PostgreSQL upload claim for job %s",
                    claim.job_id,
                )
                guard.lose()
                return

    heartbeat = Thread(
        target=renew_loop,
        name=f"upload-db-lease-{claim.job_id}",
        daemon=True,
    )
    heartbeat.start()
    try:
        yield guard
    finally:
        stopped.set()
        heartbeat.join(timeout=LEASE_SECONDS / 3 + 1)


def enqueue(job_id: str, user_id: str) -> None:
    queue = client()
    if queue is None:
        return
    try:
        queue.rpush(QUEUE_KEY, _encode(job_id, user_id, uuid4().hex))
    finally:
        queue.close()


def _encode(job_id: str, user_id: str, message_id: str) -> str:
    return json.dumps(
        {"job_id": job_id, "user_id": user_id, "message_id": message_id},
        separators=(",", ":"),
    )


def dequeue(timeout: int = 5) -> QueueMessage | None:
    queue = client()
    if queue is None:
        return None
    deadline = time.monotonic() + timeout
    try:
        while True:
            now = time.time()
            task = queue.eval(
                _CLAIM_SCRIPT,
                2,
                QUEUE_KEY,
                LEASE_KEY,
                now,
                now + LEASE_SECONDS,
            )
            if task:
                payload = json.loads(task)
                return QueueMessage(
                    job_id=str(payload["job_id"]),
                    user_id=str(payload["user_id"]),
                    lease_member=task,
                )
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    finally:
        queue.close()


def acknowledge(message: QueueMessage) -> None:
    queue = client()
    if queue is None:
        return
    try:
        queue.zrem(LEASE_KEY, message.lease_member)
    finally:
        queue.close()


def _renew(message: QueueMessage) -> bool:
    queue = client()
    if queue is None:
        return False
    try:
        now = time.time()
        renewed = queue.eval(
            _RENEW_SCRIPT,
            1,
            LEASE_KEY,
            message.lease_member,
            now + LEASE_SECONDS,
        )
        return bool(renewed)
    finally:
        queue.close()


@contextmanager
def keep_lease(message: QueueMessage) -> Iterator[None]:
    """Renew a claimed task while processing; expired leases are reclaimed by dequeue."""
    stopped = Event()

    def renew_loop() -> None:
        while not stopped.wait(LEASE_SECONDS / 3):
            try:
                if not _renew(message):
                    log.error(
                        "upload lease is no longer owned for job %s", message.job_id
                    )
            except redis.RedisError:
                log.warning(
                    "could not renew upload lease for job %s",
                    message.job_id,
                    exc_info=True,
                )
            except RuntimeError:
                log.exception("could not renew upload lease for job %s", message.job_id)

    heartbeat = Thread(
        target=renew_loop,
        name=f"upload-lease-{message.job_id}",
        daemon=True,
    )
    heartbeat.start()
    try:
        yield
    finally:
        stopped.set()
        heartbeat.join(timeout=LEASE_SECONDS / 3 + 1)


def requeue(job_id: str, user_id: str) -> None:
    enqueue(job_id, user_id)


def dead_letter(job_id: str, user_id: str, reason: str) -> None:
    queue = client()
    if queue is None:
        return
    try:
        entry = json.dumps(
            {
                "job_id": job_id,
                "user_id": user_id,
                "reason": reason[:500],
                "failed_at": time.time(),
            }
        )
        with queue.pipeline(transaction=True) as batch:
            batch.rpush(DEAD_LETTER_KEY, entry)
            batch.ltrim(DEAD_LETTER_KEY, -DEAD_LETTER_MAX, -1)
            batch.execute()
    finally:
        queue.close()
