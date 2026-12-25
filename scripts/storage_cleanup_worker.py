"""One-shot, lease-fenced managed Storage cleanup worker.

The worker remains opt-in and requires a separately reviewed database grant and
cleanup-gate activation. A claim is committed before provider I/O; completion/retry
uses a fresh transaction and the claim token.
"""
"""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker

log = logging.getLogger("vervfy.storage_cleanup_worker")

FAILURE_CODES = {
    "storage_unavailable",
    "storage_timeout",
    "storage_ambiguous",
    "storage_rejected",
    "storage_unknown",
}


def _cleanup_database_url():
    """Require an isolated cleanup credential, never the upload-worker secret."""
    raw_url = os.environ.get("VERVFY_STORAGE_CLEANUP_DATABASE_URL", "").strip()
    if not raw_url:
        raise RuntimeError("VERVFY_STORAGE_CLEANUP_DATABASE_URL is required")
    try:
        worker_url = make_url(raw_url)
        application_url = make_url(os.environ.get("DATABASE_URL", ""))
    except (ArgumentError, TypeError, ValueError):
        raise RuntimeError("Storage cleanup database configuration is invalid") from None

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
        or application_url.username == "storage_cleanup_worker"
    ):
        raise RuntimeError(
            "Storage cleanup database must use the dedicated cleanup login "
            "on the application's PostgreSQL database"
        )

    query = dict(worker_url.query)
    query["connect_timeout"] = "5"
    if os.environ.get("VERVFY_ENVIRONMENT", "").strip() == "production":
        query.update(sslmode="verify-full", gssencmode="disable")
        query.setdefault("sslrootcert", "system")
    return worker_url.set(query=query)


def cleanup_session_factory():
    """Create a one-shot pool using only the dedicated cleanup DB credential."""
    engine = create_engine(
        _cleanup_database_url(),
        pool_pre_ping=True,
        pool_size=1,
        max_overflow=0,
        pool_timeout=5,
        hide_parameters=True,
    )
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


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
            log.warning(
                "Storage object is absent but cleanup completion lease was stale"
            )
            return False
        log.info("Managed Storage cleanup completed")
        return True


def main() -> None:
    if not CleanupWorker._enabled():
        raise RuntimeError("Physical storage cleanup is disabled")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import storage_lifecycle

    binding = storage_lifecycle.configured_binding()
    sessions = cleanup_session_factory()
    storage = storage_lifecycle.SupabaseStorageDeletionAdapter(binding)
    worker = CleanupWorker(sessions, binding, storage)
    processed = worker.run_once()
    log.info("Cleanup one-shot finished (processed=%s)", processed)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
