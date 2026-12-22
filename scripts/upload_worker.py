"""Process staged uploads; retain artwork durably until guarded attachment."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import storage_lifecycle
import upload_queue
from artist_images import TheAudioDBQueue
from auth import RequestThrottle
from b2_storage import configured_adapter as configured_b2_adapter
from cover_art import resolve_cover, uploaded_cover
from db import TrackRecord, User, tenant_session
from library import Library, StaleUploadOperation
from observability import configure_logging

log = logging.getLogger("vervfy.upload_worker")
MAX_BYTES = int(os.environ.get("VERVFY_MAX_UPLOAD_MB", "50")) * 1024 * 1024
QUOTA_BYTES = (
    min(int(os.environ.get("VERVFY_USER_QUOTA_MB", "1024")), 1024) * 1024 * 1024
)
MAX_TRACKS = int(os.environ.get("VERVFY_MAX_TRACKS_PER_USER", "200"))
MAX_ATTEMPTS = 3
WORKER_CONCURRENCY = 1
WORKER_HEARTBEAT_SECONDS = 60
# Use the same shared limiter and persistent cover cache as the API process.
# This worker is a separate process, so it must own its queue instance.
_audiodb_rate_limiter = RequestThrottle(os.environ.get("REDIS_URL"))
audiodb_queue = TheAudioDBQueue(_audiodb_rate_limiter.allow)


def _log_heartbeat(
    worker_state: str,
    *,
    jobs_completed: int = 0,
    poll_errors: int = 0,
) -> None:
    log.info(
        "Upload worker heartbeat",
        extra={
            "event": "upload_worker_heartbeat",
            "worker_state": worker_state,
            "concurrency": WORKER_CONCURRENCY,
            "queue_backend": "postgresql",
            "redis_wakeup": "optional",
            "jobs_completed": jobs_completed,
            "poll_errors": poll_errors,
            **upload_queue.worker_database_pool_snapshot(),
        },
    )


def _artwork_rows(session, claim: upload_queue.UploadJobClaim):
    storage_lifecycle.bound_transaction(session)
    if session.get(User, claim.user_id, with_for_update=True) is None:
        return None, None
    job = upload_queue.get_claimed_upload_job(session, claim)
    track = (
        session.get(
            TrackRecord,
            {"id": job.track_id, "user_id": claim.user_id},
            with_for_update=True,
        )
        if job and job.track_id
        else None
    )
    return job, track


def _complete_artwork(
    claim: upload_queue.UploadJobClaim,
    lease_guard: upload_queue.LeaseGuard | None = None,
) -> bool:
    """Snapshot -> bounded I/O without business locks -> fenced atomic attach.

    Concurrent attempts may create extra held candidates, but only one may consume
    the durable source. Retried completed jobs never reapply an attached cover.
    """
    with tenant_session(claim.user_id) as session:
        job, track = _artwork_rows(session, claim)
        if job is None:
            return True
        if job.status != "completed":
            return False
        if job.cover_data is None:
            return True
        if (
            track is None
            or job.processing_token is None
            or track.media_version != job.processing_token
        ):
            if not upload_queue.set_upload_job_artwork_error(
                session, claim, job.track_id, "track_changed_initial"
            ):
                return False
            session.commit()
            return True
        original = bytes(job.cover_data)
        fence, track_id = job.processing_token, job.track_id
    if lease_guard is not None:
        lease_guard.check()
    try:
        image = uploaded_cover(original)
    except ValueError:
        image = None
    if image is None:
        # Recheck the source below before reporting its held status.
        path = None
    else:
        if lease_guard is not None:
            lease_guard.check()
        path = storage_lifecycle.upload_bytes(
            claim.user_id, "track-cover", image
        )
    if lease_guard is not None:
        lease_guard.check()
    # No user/job/track row or SQL connection was held during upload/verification.
    with tenant_session(claim.user_id) as session:
        job, track = _artwork_rows(session, claim)
        if job is None or job.cover_data is None:
            return True
        if job.status != "completed":
            return False
        if (
            job.track_id != track_id
            or job.processing_token != fence
            or bytes(job.cover_data) != original
        ):
            return False  # A different durable operation owns the current source.
        if track is None or track.media_version != fence:
            if not upload_queue.set_upload_job_artwork_error(
                session, claim, track_id, "track_changed_final"
            ):
                return False
            session.commit()
            return True
        if path is None:
            if not upload_queue.set_upload_job_artwork_error(
                session, claim, track_id, "decode_failed"
            ):
                return False
            session.commit()
            return True
        track.cover_path = path
        track.cover_data = None
        track.cover_source = "upload"
        track.cover_url = None
        track.has_cover = True
        track.media_version = uuid.uuid4()
        session.flush()
        session.refresh(track, ["cover_path", "media_version"])
        if track.cover_path != path:
            raise RuntimeError("Artwork attachment was not confirmed")
        if not upload_queue.finish_upload_job_artwork(
            session, claim, track_id, original
        ):
            raise StaleUploadOperation("Upload artwork source was superseded")
        session.commit()
        return True


def process(
    claim: upload_queue.UploadJobClaim,
    lease_guard: upload_queue.LeaseGuard | None = None,
    b2_adapter=None,
) -> bool:
    """True allows queue acknowledgement; False leaves its durable lease intact."""
    # Backward-compatible call form used by pause and maintenance checks.
    # It deliberately creates no database claim and performs no I/O.
    if isinstance(claim, str) and isinstance(lease_guard, str):
        job_id = claim
        user_id = lease_guard
        try:
            storage_lifecycle.require_storage_writes_enabled()
        except storage_lifecycle.StorageWritersPaused:
            return False
        claim = upload_queue.UploadJobClaim(
            job_id=job_id,
            user_id=user_id,
            lease_token=uuid.uuid4(),
            processing_token=None,
            status="pending",
        )
        lease_guard = None
    job_id = claim.job_id
    user_id = claim.user_id
    def check_lease() -> None:
        if lease_guard is not None:
            lease_guard.check()
    try:
        check_lease()
        storage_lifecycle.require_storage_writes_enabled()
    except storage_lifecycle.StorageWritersPaused:
        return False
    audio_path = None
    try:
        check_lease()
        with tenant_session(user_id) as session:
            storage_lifecycle.bound_transaction(session)
            job = upload_queue.get_claimed_upload_job(session, claim)
            if job is None:
                return False
            artwork_retry = job.status == "completed" and job.cover_data is not None
            if artwork_retry:
                if job.status != claim.status:
                    return False
            elif (
                job.status != "processing"
                or claim.processing_token is None
                or job.processing_token != claim.processing_token
                or not job.storage_path
            ):
                return False
            else:
                filename = job.filename
                has_sidecar = job.cover_data is not None
                with tempfile.NamedTemporaryFile(
                    suffix=os.path.splitext(filename)[1], delete=False
                ) as source:
                    audio_path = source.name
            session.commit()
        if artwork_retry:
            check_lease()
            return _complete_artwork(claim, lease_guard)
        check_lease()
        with tenant_session(user_id) as session:
            storage_lifecycle.bound_transaction(session)
            job = upload_queue.get_claimed_upload_job(session, claim)
            if not job or not job.storage_path:
                raise StaleUploadOperation("Upload source was superseded")
            storage_lifecycle.download_staged(
                session, job.storage_path, audio_path, MAX_BYTES
            )
            session.commit()
        check_lease()
        upload_options = {
            "quota_bytes": QUOTA_BYTES,
            "max_tracks": MAX_TRACKS,
            "job_context": (
                job_id,
                claim.processing_token,
                claim.lease_token,
            ),
        }
        if b2_adapter is not None:
            upload_options["b2_adapter"] = b2_adapter
        track = Library(user_id).add_upload_file(
            filename, audio_path, **upload_options
        )
        if track is None:
            raise ValueError("Could not parse uploaded audio")
        check_lease()
        completed_claim = upload_queue.UploadJobClaim(
            job_id=claim.job_id,
            user_id=claim.user_id,
            lease_token=claim.lease_token,
            processing_token=None,
            status="completed",
        )
        with tenant_session(user_id) as session:
            storage_lifecycle.bound_transaction(session)
            completed_job = upload_queue.get_claimed_upload_job(
                session, completed_claim
            )
        if completed_job is None:
            return False
        completed_claim = upload_queue.UploadJobClaim(
            job_id=claim.job_id,
            user_id=claim.user_id,
            lease_token=claim.lease_token,
            processing_token=completed_job.processing_token,
            status="completed",
        )
        artwork_complete = _complete_artwork(completed_claim, lease_guard)
        if has_sidecar or not artwork_complete:
            return artwork_complete
        check_lease()
        try:
            asyncio.run(
                resolve_cover(
                    user_id,
                    track.id,
                    lookup_audiodb=audiodb_queue.lookup_track_cover,
                    prefer_audiodb=True,
                    embedded_checked=bool(
                        getattr(track, "embedded_cover_checked", False)
                    ),
                )
            )
        except Exception:
            log.exception("Cover lookup failed after upload job %s", job_id)
        return True
    except upload_queue.LeaseLost:
        log.warning("Upload lease lost; stopping job %s", job_id)
        return False
    except StaleUploadOperation:
        log.info("Upload attempt superseded for job %s", job_id)
        # A stale delivery must not acknowledge another worker's active lease.
        return False
    except Exception as exc:
        log.exception(
            "Upload job %s failed",
            job_id,
            extra={
                "event": "upload_job_failed",
                "component": "worker",
                "operation": "process",
                "error_type": type(exc).__name__,
            },
        )
        with tenant_session(user_id) as session:
            storage_lifecycle.bound_transaction(session)
            outcome = upload_queue.record_upload_job_failure(
                session, claim, MAX_ATTEMPTS
            )
            session.commit()
        if outcome == "stale":
            return False
        if outcome == "failed":
            try:
                upload_queue.dead_letter(
                    job_id, user_id, "Upload processing exhausted retries"
                )
            except Exception:
                log.exception(
                    "could not record terminal upload failure for job %s; "
                    "the database job status is failed",
                    job_id,
                )
        return True
    finally:
        if audio_path:
            try:
                os.unlink(audio_path)
            except OSError:
                log.warning("Could not remove temporary upload file")


def run(stop_event: Event) -> None:
    if os.environ.get("VERVFY_UPLOAD_WORKER_ENABLED") != "1":
        log.info(
            "Upload worker disabled",
            extra={
                "event": "upload_worker_disabled",
                "worker_state": "disabled",
            },
        )
        while not stop_event.wait(WORKER_HEARTBEAT_SECONDS):
            log.info(
                "Upload worker heartbeat",
                extra={
                    "event": "upload_worker_heartbeat",
                    "worker_state": "disabled",
                    "concurrency": WORKER_CONCURRENCY,
                    "queue_backend": "postgresql",
                    "redis_wakeup": "optional",
                },
            )
        return
    if os.environ.get("VERVFY_ASYNC_UPLOADS") != "1":
        raise RuntimeError(
            "VERVFY_UPLOAD_WORKER_ENABLED requires VERVFY_ASYNC_UPLOADS=1"
        )
    b2_adapter = None
    if os.environ.get("VERVFY_B2_ENABLED") == "1":
        b2_adapter = configured_b2_adapter()
        if b2_adapter is None:
            raise RuntimeError("Upload worker requires an initialized B2 adapter")
    upload_queue.validate_production_configuration()
    upload_queue.validate_worker_database_configuration()
    upload_queue.ping_worker_database()
    log.info(
        "Upload worker ready",
        extra={
            "event": "upload_worker_started",
            "worker_state": "polling",
            "concurrency": WORKER_CONCURRENCY,
            "queue_backend": "postgresql",
            "redis_wakeup": "optional",
            **upload_queue.worker_database_pool_snapshot(),
        },
    )
    heartbeat_at = time.monotonic()
    jobs_completed = 0
    poll_errors = 0
    while not stop_event.is_set():
        if time.monotonic() - heartbeat_at >= WORKER_HEARTBEAT_SECONDS:
            _log_heartbeat(
                "polling",
                jobs_completed=jobs_completed,
                poll_errors=poll_errors,
            )
            heartbeat_at = time.monotonic()
            jobs_completed = 0
            poll_errors = 0
        try:
            storage_lifecycle.require_storage_writes_enabled()
        except storage_lifecycle.StorageWritersPaused:
            stop_event.wait(1)
            continue
        try:
            claim = upload_queue.claim_next(max_attempts=MAX_ATTEMPTS)
        except Exception:
            poll_errors += 1
            log.exception(
                "could not claim PostgreSQL upload job; retrying",
                extra={
                    "event": "upload_worker_poll_failed",
                    "component": "database",
                    "operation": "claim",
                },
            )
            stop_event.wait(5)
            continue

        message = None
        if claim is None:
            try:
                message = upload_queue.dequeue(timeout=1)
            except Exception:
                log.exception(
                    "upload queue hint unavailable; PostgreSQL polling continues",
                    extra={
                        "event": "upload_worker_hint_failed",
                        "component": "redis",
                        "operation": "dequeue",
                    },
                )
                stop_event.wait(1)
                continue
            if message is None:
                stop_event.wait(1)
                continue
            try:
                claim = upload_queue.claim_next(max_attempts=MAX_ATTEMPTS)
            except Exception:
                poll_errors += 1
                log.exception(
                    "could not claim PostgreSQL upload job; retrying",
                    extra={
                        "event": "upload_worker_poll_failed",
                        "component": "database",
                        "operation": "claim",
                    },
                )
                continue
            if claim is None:
                try:
                    upload_queue.acknowledge(message)
                except Exception:
                    log.exception("could not acknowledge stale upload queue hint")
                stop_event.wait(1)
                continue

        if message is None:
            try:
                message = upload_queue.dequeue(timeout=0)
            except Exception:
                log.warning(
                    "upload queue hint unavailable; processing PostgreSQL claim",
                    exc_info=True,
                )

        log.info(
            "processing PostgreSQL upload claim %s for job %s",
            claim.lease_token,
            claim.job_id,
        )
        try:
            with upload_queue.keep_database_lease(claim) as lease_guard:
                if message is None:
                    completed = (
                        process(claim, lease_guard, b2_adapter)
                        if b2_adapter is not None
                        else process(claim, lease_guard)
                    )
                else:
                    with upload_queue.keep_lease(message):
                        completed = (
                            process(claim, lease_guard, b2_adapter)
                            if b2_adapter is not None
                            else process(claim, lease_guard)
                        )
                lease_guard.check()
            if completed:
                upload_queue.release_claim(claim)
                jobs_completed += 1
                if message is not None:
                    upload_queue.acknowledge(message)
                log.info(
                    "finished upload job %s",
                    claim.job_id,
                    extra={
                        "event": "upload_job_completed",
                        "component": "worker",
                        "operation": "process",
                    },
                )
            else:
                log.warning(
                    "upload job %s remains leased for PostgreSQL recovery",
                    claim.job_id,
                    extra={
                        "event": "upload_job_recovery_pending",
                        "component": "worker",
                        "operation": "release",
                    },
                )
        except Exception:
            log.exception(
                "worker failed while processing job %s",
                claim.job_id,
                extra={
                    "event": "upload_worker_process_failed",
                    "component": "worker",
                    "operation": "process",
                },
            )
    if b2_adapter is not None:
        close = getattr(getattr(b2_adapter, "client", None), "close", None)
        if callable(close):
            close()


def main() -> None:
    configure_logging()
    stop_event = Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_event.set())
    signal.signal(signal.SIGINT, lambda _signum, _frame: stop_event.set())
    try:
        run(stop_event)
    except Exception:
        log.exception("upload worker startup failed")
        raise


if __name__ == "__main__":
    main()
