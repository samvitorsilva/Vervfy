"""One-shot, lease-fenced managed Storage cleanup worker.

The worker remains opt-in and requires a separately reviewed database grant and
cleanup-gate activation. A claim is committed before provider I/O; completion/retry
uses a fresh transaction and the claim token.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy import text

log = logging.getLogger("vervfy.storage_cleanup_worker")

FAILURE_CODES = {
    "storage_unavailable",
    "storage_timeout",
    "storage_ambiguous",
    "storage_rejected",
    "storage_unknown",
}


class CleanupStorageFailure(RuntimeError):
    def __init__(self, code: str):
        if code not in FAILURE_CODES:
            raise ValueError("Invalid cleanup storage failure code")
        self.code = code
        super().__init__(code)


class IdempotentStorage(Protocol):
    def delete_if_present(self, path: str) -> None:
        """Return only after provider-side absence is independently confirmed."""


@dataclass(frozen=True)
class CleanupClaim:
    object_id: str
    path: str
    token: str


class CleanupWorker:
    def __init__(self, sessions, binding, storage: IdempotentStorage):
        if sessions is None or storage is None:
            raise ValueError("Explicit database sessions and storage adapter required")
        self.sessions = sessions
        self.binding = binding
        self.storage = storage

    @staticmethod
    def _enabled() -> bool:
        return os.environ.get("VERVFY_PHYSICAL_STORAGE_CLEANUP", "").strip() == "1"

    @staticmethod
    def _bound_transaction(session) -> None:
        session.execute(text("SET LOCAL lock_timeout='1000ms'"))
        session.execute(text("SET LOCAL statement_timeout='5000ms'"))
        session.execute(text("SET LOCAL idle_in_transaction_session_timeout='70000ms'"))

    def _assert_database_and_namespace(self, session) -> None:
        if self.binding is None:
            raise RuntimeError("Explicit storage namespace identity required")
        if session.bind.dialect.name != "postgresql":
            raise RuntimeError("Cleanup requires PostgreSQL")
        identity = session.execute(
            text("SELECT current_user, current_database()")
        ).one()
        if (
            identity.current_user != "storage_cleanup_worker"
            or identity.current_database != "postgres"
        ):
            raise RuntimeError(
                "Cleanup requires the dedicated worker role on the postgres database"
            )
        if (
            self.binding.environment != "production"
            or os.environ.get("VERVFY_ENVIRONMENT", "").strip() != "production"
        ):
            raise RuntimeError("Cleanup is restricted to the bound production namespace")
        enabled = session.execute(
            text("""
                SELECT vervfy_storage.cleanup_enabled(
                    :namespace_id, :environment, :endpoint, :bucket
                )
            """),
            {
                "namespace_id": self.binding.namespace_id,
                "environment": self.binding.environment,
                "endpoint": self.binding.endpoint,
                "bucket": self.binding.bucket,
            },
        ).scalar_one()
        if enabled is not True:
            raise RuntimeError("Physical cleanup namespace is not explicitly enabled")

    def _claim(self) -> CleanupClaim | None:
        with self.sessions() as session:
            self._bound_transaction(session)
            self._assert_database_and_namespace(session)
            row = session.execute(
                text("""
                    SELECT object_id, object_path, claim_token
                    FROM vervfy_storage.claim_next_cleanup()
                """)
            ).one_or_none()
            if row is None:
                session.commit()
                return None
            claim = CleanupClaim(
                object_id=str(row.object_id),
                path=row.object_path,
                token=str(row.claim_token),
            )
            # The boundary validates the exact namespace/path while the claim
            # transaction is still open. Commit before any network operation.
            from storage_namespace import ManagedStorageBoundary

            ManagedStorageBoundary(session.connection(), self.binding).validate(
                claim.path
            )
            session.commit()
            return claim

    @staticmethod
    def _failure_code(error: Exception) -> str:
        code = getattr(error, "code", None)
        if code in FAILURE_CODES:
            return code
        if isinstance(error, TimeoutError) or "deadline" in str(error).lower():
            return "storage_timeout"
        return "storage_unknown"

    def _record_failure(self, claim: CleanupClaim, code: str) -> bool:
        with self.sessions() as session:
            self._bound_transaction(session)
            completed = session.execute(
                text("""
                    SELECT vervfy_storage.retry_cleanup(
                        CAST(:object_id AS uuid), CAST(:claim_token AS uuid), :error_code
                    )
                """),
                {
                    "object_id": claim.object_id,
                    "claim_token": claim.token,
                    "error_code": code,
                },
            ).scalar_one()
            session.commit()
            return bool(completed)

    def _record_success(self, claim: CleanupClaim) -> bool:
        with self.sessions() as session:
            self._bound_transaction(session)
            completed = session.execute(
                text("""
                    SELECT vervfy_storage.complete_cleanup(
                        CAST(:object_id AS uuid), CAST(:claim_token AS uuid)
                    )
                """),
                {
                    "object_id": claim.object_id,
                    "claim_token": claim.token,
                },
            ).scalar_one()
            session.commit()
            return bool(completed)

    def run_once(self) -> bool:
        if not self._enabled():
            raise RuntimeError(
                "Physical storage cleanup is disabled; "
                "set VERVFY_PHYSICAL_STORAGE_CLEANUP=1 only after reviewed activation"
            )

        claim = self._claim()
        if claim is None:
            return False

        # No database session or row lock is held during provider network I/O.
        try:
            self.storage.delete_if_present(claim.path)
        except Exception as exc:
            code = self._failure_code(exc)
            if not self._record_failure(claim, code):
                log.warning(
                    "Cleanup failure could not be recorded because its lease expired"
                )
                return False
            log.warning("Managed Storage cleanup attempt deferred (%s)", code)
            return True

        if not self._record_success(claim):
            # Provider absence is confirmed, but an expired/stale token must never
            # complete another worker's lease. A later retry is idempotent.
            log.warning(
                "Storage object is absent but cleanup completion lease was stale"
            )
            return False
        log.info("Managed Storage cleanup completed")
        return True


def main() -> None:
    if not CleanupWorker._enabled():
        raise RuntimeError("Physical storage cleanup is disabled")
    # Import configuration only after this script's repository path is available.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import storage_lifecycle
    import upload_queue

    binding = storage_lifecycle.configured_binding()
    sessions = upload_queue.worker_session_factory()
    storage = storage_lifecycle.SupabaseStorageDeletionAdapter(binding)
    worker = CleanupWorker(sessions, binding, storage)
    processed = worker.run_once()
    log.info("Cleanup one-shot finished (processed=%s)", processed)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
