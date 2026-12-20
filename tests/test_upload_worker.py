from __future__ import annotations

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import redis

from scripts import upload_worker


class UploadWorkerCoverTests(unittest.TestCase):
    @staticmethod
    def claim(job, status="processing"):
        lease_token = uuid4()
        processing_token = uuid4() if status == "processing" else None
        job.status = status
        job.queue_lease_token = lease_token
        job.processing_token = processing_token
        return upload_worker.upload_queue.UploadJobClaim(
            job_id="job-1",
            user_id="user-1",
            lease_token=lease_token,
            processing_token=processing_token,
            status=status,
        )

    def test_staged_upload_reuses_embedded_artwork_check(self) -> None:
        job = SimpleNamespace(
            status="processing",
            storage_path="staged/audio",
            filename="Artist - Song.mp3",
            cover_data=None,
            processing_token=uuid4(),
            queue_lease_token=None,
            attempts=1,
        )
        claim = self.claim(job)
        session = Mock()
        completed_job = SimpleNamespace(
            status="completed",
            storage_path=None,
            filename=job.filename,
            cover_data=None,
            processing_token=claim.processing_token,
        )
        track = SimpleNamespace(id="track-1", embedded_cover_checked=True)
        library = Mock()
        library.add_upload_file.return_value = track
        b2_adapter = Mock()
        resolved: dict[str, object] = {}

        async def capture_resolution(user_id: str, track_id: str, **kwargs) -> None:
            resolved.update(kwargs)

        with (
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker.storage_lifecycle, "bound_transaction"),
            patch.object(upload_worker.storage_lifecycle, "download_staged"),
            patch.object(
                upload_worker, "tenant_session", return_value=nullcontext(session)
            ),
            patch.object(
                upload_worker.upload_queue,
                "get_claimed_upload_job",
                side_effect=[job, job, completed_job],
            ),
            patch.object(upload_worker, "Library", return_value=library),
            patch.object(upload_worker, "_complete_artwork", return_value=True),
            patch.object(
                upload_worker, "resolve_cover", side_effect=capture_resolution
            ),
        ):
            self.assertTrue(upload_worker.process(claim, b2_adapter=b2_adapter))

        self.assertIs(
            library.add_upload_file.call_args.kwargs["b2_adapter"], b2_adapter
        )
        self.assertTrue(resolved["embedded_checked"])
        self.assertTrue(resolved["prefer_audiodb"])
        self.assertEqual(
            resolved["lookup_audiodb"],
            upload_worker.audiodb_queue.lookup_track_cover,
        )

    def test_failed_attempt_waits_for_durable_lease_expiry_before_retry(self) -> None:
        job = SimpleNamespace(
            status="processing",
            storage_path="staged/audio",
            filename="Artist - Song.mp3",
            cover_data=None,
            processing_token=uuid4(),
            queue_lease_token=None,
            queue_lease_expires_at=123,
            retry_not_before=None,
            attempts=1,
        )
        claim = self.claim(job)
        session = Mock()
        with (
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker.storage_lifecycle, "bound_transaction"),
            patch.object(
                upload_worker.storage_lifecycle,
                "download_staged",
                side_effect=OSError("synthetic staged read failure"),
            ),
            patch.object(
                upload_worker, "tenant_session", return_value=nullcontext(session)
            ),
            patch.object(
                upload_worker.upload_queue,
                "get_claimed_upload_job",
                side_effect=[job, job],
            ),
            patch.object(
                upload_worker.upload_queue,
                "record_upload_job_failure",
                return_value="retry",
            ) as record_failure,
        ):
            self.assertTrue(upload_worker.process(claim))

        self.assertEqual(job.status, "processing")
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.processing_token, claim.processing_token)
        record_failure.assert_called_once_with(session, claim, upload_worker.MAX_ATTEMPTS)

    def test_exhausted_attempt_is_failed_and_dead_lettered(self) -> None:
        job = SimpleNamespace(
            status="processing",
            storage_path="staged/audio",
            filename="Artist - Song.mp3",
            cover_data=None,
            processing_token=uuid4(),
            queue_lease_token=None,
            queue_lease_expires_at=123,
            retry_not_before=None,
            attempts=upload_worker.MAX_ATTEMPTS,
        )
        claim = self.claim(job)
        session = Mock()
        with (
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker.storage_lifecycle, "bound_transaction"),
            patch.object(
                upload_worker.storage_lifecycle,
                "download_staged",
                side_effect=OSError("synthetic staged read failure"),
            ),
            patch.object(
                upload_worker, "tenant_session", return_value=nullcontext(session)
            ),
            patch.object(
                upload_worker.upload_queue,
                "get_claimed_upload_job",
                side_effect=[job, job],
            ),
            patch.object(
                upload_worker.upload_queue,
                "record_upload_job_failure",
                return_value="failed",
            ),
            patch.object(upload_worker.upload_queue, "dead_letter") as dead_letter,
        ):
            self.assertTrue(upload_worker.process(claim))

        self.assertEqual(job.status, "processing")
        self.assertEqual(job.attempts, upload_worker.MAX_ATTEMPTS)
        dead_letter.assert_called_once_with(
            "job-1", "user-1", "Upload processing exhausted retries"
        )

    def test_duplicate_delivery_of_completed_job_is_a_noop(self) -> None:
        job = SimpleNamespace(
            status="completed",
            storage_path="staged/audio",
            cover_data=None,
            processing_token=None,
            queue_lease_token=None,
        )
        claim = self.claim(job, status="completed")
        session = Mock()
        with (
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker.storage_lifecycle, "bound_transaction"),
            patch.object(
                upload_worker, "tenant_session", return_value=nullcontext(session)
            ),
            patch.object(
                upload_worker.upload_queue,
                "get_claimed_upload_job",
                return_value=job,
            ),
            patch.object(upload_worker, "Library") as library,
        ):
            self.assertFalse(upload_worker.process(claim))
        library.assert_not_called()

    def test_worker_claims_database_job_without_a_redis_message(self) -> None:
        class StopAfterWait:
            stopped = False

            def is_set(self) -> bool:
                return self.stopped

            def wait(self, _seconds: float) -> bool:
                self.stopped = True
                return True

        stop = StopAfterWait()
        claim = upload_worker.upload_queue.UploadJobClaim(
            job_id="job-1",
            user_id="user-1",
            lease_token=uuid4(),
            processing_token=uuid4(),
            status="processing",
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "VERVFY_ENVIRONMENT": "development",
                    "VERVFY_UPLOAD_WORKER_ENABLED": "1",
                    "VERVFY_ASYNC_UPLOADS": "1",
                },
            ),
            patch.object(
                upload_worker.upload_queue, "validate_production_configuration"
            ),
            patch.object(
                upload_worker.upload_queue, "validate_worker_database_configuration"
            ),
            patch.object(upload_worker.upload_queue, "ping_worker_database"),
            patch.object(
                upload_worker.upload_queue,
                "claim_next",
                side_effect=[claim, None],
            ),
            patch.object(
                upload_worker.upload_queue,
                "dequeue",
                return_value=None,
            ),
            patch.object(
                upload_worker.upload_queue,
                "keep_database_lease",
                return_value=nullcontext(upload_worker.upload_queue.LeaseGuard()),
            ),
            patch.object(upload_worker.upload_queue, "release_claim") as release,
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker, "process", return_value=True) as process,
        ):
            upload_worker.run(stop)

        process.assert_called_once()
        self.assertEqual(process.call_args.args[0], claim)
        self.assertIsNotNone(process.call_args.args[1])
        release.assert_called_once_with(claim)

    def test_worker_releases_claim_after_retry_is_scheduled(self) -> None:
        class StopAfterWait:
            stopped = False

            def is_set(self) -> bool:
                return self.stopped

            def wait(self, _seconds: float) -> bool:
                self.stopped = True
                return True

        stop = StopAfterWait()
        claim = upload_worker.upload_queue.UploadJobClaim(
            job_id="job-1",
            user_id="user-1",
            lease_token=uuid4(),
            processing_token=uuid4(),
            status="processing",
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "VERVFY_ENVIRONMENT": "development",
                    "VERVFY_UPLOAD_WORKER_ENABLED": "1",
                    "VERVFY_ASYNC_UPLOADS": "1",
                },
            ),
            patch.object(
                upload_worker.upload_queue, "validate_production_configuration"
            ),
            patch.object(
                upload_worker.upload_queue, "validate_worker_database_configuration"
            ),
            patch.object(upload_worker.upload_queue, "ping_worker_database"),
            patch.object(
                upload_worker.upload_queue,
                "claim_next",
                side_effect=[claim, None],
            ),
            patch.object(upload_worker.upload_queue, "dequeue", return_value=None),
            patch.object(
                upload_worker.upload_queue,
                "keep_database_lease",
                return_value=nullcontext(upload_worker.upload_queue.LeaseGuard()),
            ),
            patch.object(upload_worker.upload_queue, "release_claim") as release,
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker, "process", return_value=True) as process,
        ):
            upload_worker.run(stop)

        process.assert_called_once()
        release.assert_called_once_with(claim)

    def test_duplicate_redis_hint_does_not_process_without_a_database_claim(
        self,
    ) -> None:
        class StopAfterWait:
            stopped = False

            def is_set(self) -> bool:
                return self.stopped

            def wait(self, _seconds: float) -> bool:
                self.stopped = True
                return True

        stop = StopAfterWait()
        message = upload_worker.upload_queue.QueueMessage(
            job_id="job-1", user_id="user-1", lease_member="delivery-1"
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "VERVFY_ENVIRONMENT": "development",
                    "VERVFY_UPLOAD_WORKER_ENABLED": "1",
                    "VERVFY_ASYNC_UPLOADS": "1",
                },
            ),
            patch.object(
                upload_worker.upload_queue, "validate_production_configuration"
            ),
            patch.object(
                upload_worker.upload_queue, "validate_worker_database_configuration"
            ),
            patch.object(upload_worker.upload_queue, "ping_worker_database"),
            patch.object(
                upload_worker.upload_queue,
                "claim_next",
                side_effect=[None, None],
            ),
            patch.object(
                upload_worker.upload_queue,
                "dequeue",
                side_effect=[message, redis.ConnectionError("synthetic Redis loss")],
            ),
            patch.object(upload_worker.upload_queue, "acknowledge") as acknowledge,
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker, "process") as process,
        ):
            upload_worker.run(stop)

        acknowledge.assert_called_once_with(message)
        process.assert_not_called()

    def test_queue_outage_is_logged_and_worker_loop_can_stop(self) -> None:
        class StopAfterWait:
            stopped = False

            def is_set(self) -> bool:
                return self.stopped

            def wait(self, _seconds: float) -> bool:
                self.stopped = True
                return True

        stop = StopAfterWait()
        with (
            patch.dict(
                "os.environ",
                {
                    "VERVFY_ENVIRONMENT": "development",
                    "VERVFY_UPLOAD_WORKER_ENABLED": "1",
                    "VERVFY_ASYNC_UPLOADS": "1",
                },
            ),
            patch.object(
                upload_worker.upload_queue, "validate_production_configuration"
            ),
            patch.object(
                upload_worker.upload_queue, "validate_worker_database_configuration"
            ),
            patch.object(upload_worker.upload_queue, "ping_worker_database"),
            patch.object(upload_worker.upload_queue, "claim_next", return_value=None),
            patch.object(
                upload_worker.upload_queue,
                "dequeue",
                side_effect=redis.ConnectionError("synthetic Redis outage"),
            ) as dequeue,
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            self.assertLogs("vervfy.upload_worker", level="ERROR") as logs,
        ):
            upload_worker.run(stop)

        dequeue.assert_called_once()
        self.assertIn(
            "upload queue hint unavailable; PostgreSQL polling continues",
            logs.output[0],
        )

    def test_worker_recovers_database_job_after_redis_loss(self) -> None:
        class StopAfterRecovery:
            stopped = False
            waits = 0

            def is_set(self) -> bool:
                return self.stopped

            def wait(self, _seconds: float) -> bool:
                self.waits += 1
                self.stopped = self.waits >= 2
                return self.stopped

        stop = StopAfterRecovery()
        claim = upload_worker.upload_queue.UploadJobClaim(
            job_id="recovered-job",
            user_id="user-1",
            lease_token=uuid4(),
            processing_token=uuid4(),
            status="processing",
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "VERVFY_ENVIRONMENT": "development",
                    "VERVFY_UPLOAD_WORKER_ENABLED": "1",
                    "VERVFY_ASYNC_UPLOADS": "1",
                },
            ),
            patch.object(
                upload_worker.upload_queue, "validate_production_configuration"
            ),
            patch.object(
                upload_worker.upload_queue, "validate_worker_database_configuration"
            ),
            patch.object(upload_worker.upload_queue, "ping_worker_database"),
            patch.object(
                upload_worker.upload_queue,
                "claim_next",
                side_effect=[None, claim, None],
            ) as claim_next,
            patch.object(
                upload_worker.upload_queue,
                "dequeue",
                side_effect=[
                    redis.ConnectionError("synthetic Redis loss"),
                    redis.ConnectionError("synthetic Redis loss"),
                    None,
                ],
            ),
            patch.object(
                upload_worker.upload_queue,
                "keep_database_lease",
                return_value=nullcontext(upload_worker.upload_queue.LeaseGuard()),
            ),
            patch.object(upload_worker.upload_queue, "release_claim") as release,
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker, "process", return_value=True) as process,
        ):
            upload_worker.run(stop)

        self.assertEqual(claim_next.call_count, 3)
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0], claim)
        release.assert_called_once_with(claim)

    def test_worker_recovers_after_postgres_claim_outage(self) -> None:
        class StopAfterRecovery:
            stopped = False
            waits = 0

            def is_set(self) -> bool:
                return self.stopped

            def wait(self, _seconds: float) -> bool:
                self.waits += 1
                self.stopped = self.waits >= 2
                return self.stopped

        stop = StopAfterRecovery()
        claim = upload_worker.upload_queue.UploadJobClaim(
            job_id="recovered-job",
            user_id="user-1",
            lease_token=uuid4(),
            processing_token=uuid4(),
            status="processing",
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "VERVFY_ENVIRONMENT": "development",
                    "VERVFY_UPLOAD_WORKER_ENABLED": "1",
                    "VERVFY_ASYNC_UPLOADS": "1",
                },
            ),
            patch.object(
                upload_worker.upload_queue, "validate_production_configuration"
            ),
            patch.object(
                upload_worker.upload_queue, "validate_worker_database_configuration"
            ),
            patch.object(upload_worker.upload_queue, "ping_worker_database"),
            patch.object(
                upload_worker.upload_queue,
                "claim_next",
                side_effect=[RuntimeError("synthetic PostgreSQL outage"), claim, None],
            ) as claim_next,
            patch.object(upload_worker.upload_queue, "dequeue", return_value=None),
            patch.object(
                upload_worker.upload_queue,
                "keep_database_lease",
                return_value=nullcontext(upload_worker.upload_queue.LeaseGuard()),
            ),
            patch.object(upload_worker.upload_queue, "release_claim") as release,
            patch.object(
                upload_worker.storage_lifecycle, "require_storage_writes_enabled"
            ),
            patch.object(upload_worker, "process", return_value=True) as process,
            self.assertLogs("vervfy.upload_worker", level="ERROR") as logs,
        ):
            upload_worker.run(stop)

        self.assertEqual(claim_next.call_count, 3)
        self.assertIn("could not claim PostgreSQL upload job; retrying", logs.output[0])
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0], claim)
        release.assert_called_once_with(claim)


if __name__ == "__main__":
    unittest.main()
