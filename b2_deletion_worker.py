"""Dedicated B2 physical-deletion worker.

The worker uses a separate database login and B2 application key. It has no
direct table DML; all queue state changes go through narrowly scoped database
procedures. Physical deletion is impossible while the database gate is closed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import urllib.error
import urllib.request
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from b2_deletion_provider import (
    B2DeletionHold,
    B2DeletionBoundaryError,
    B2DeletionProvider,
    B2DeletionRetry,
    B2DeletionTarget,
)
from b2_deletion_s3 import build_b2_deletion_transport
from b2_storage import B2Error
from scripts.production_migration import PRODUCTION_PROJECT_REF


log = logging.getLogger("vervfy.b2_deletion_worker")
WORKER_ROLE = "b2_deletion_worker"
FORBIDDEN_PG_ENV = (
    "PGHOST",
    "PGHOSTADDR",
    "PGPORT",
    "PGDATABASE",
    "PGUSER",
    "PGPASSWORD",
    "PGOPTIONS",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGSSLMODE",
    "PGSSLROOTCERT",
    "PGSSLCERT",
    "PGSSLKEY",
    "PGSSLCRL",
    "PGSSLCRLDIR",
    "PGTARGETSESSIONATTRS",
)


class WorkerDisabled(RuntimeError):
    """The dedicated worker has not been explicitly enabled."""


class WorkerConfigurationError(RuntimeError):
    """The worker configuration does not match the reviewed production target."""


@dataclass(frozen=True)
class WorkerConfig:
    database_url: URL
    ca_file: Path
    b2_key_id: str
    b2_application_key: str
    batch_size: int
    lease_seconds: int
    poll_seconds: int


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise WorkerConfigurationError(f"Required setting {name} is missing")
    return value


def load_worker_config(env: Mapping[str, str] | None = None) -> WorkerConfig:
    values = os.environ if env is None else env
    if values.get("VERVFY_ENVIRONMENT", "").strip().lower() != "production":
        raise WorkerConfigurationError("B2 deletion worker is production-only")
    if values.get("VERVFY_B2_DELETION_WORKER_ENABLED") != "1":
        raise WorkerDisabled("B2 deletion worker is not explicitly enabled")
    for name in FORBIDDEN_PG_ENV:
        if values.get(name, "").strip():
            raise WorkerConfigurationError(f"Unset {name}; use the dedicated database URL")

    ca_file = Path(_required(values, "VERVFY_B2_DELETION_CA_FILE"))
    if not ca_file.is_absolute():
        raise WorkerConfigurationError("B2 deletion CA file must be an absolute path")
    try:
        resolved_ca = ca_file.resolve(strict=True)
    except OSError:
        raise WorkerConfigurationError("B2 deletion CA file is unavailable") from None
    if not resolved_ca.is_file() or not os.access(resolved_ca, os.R_OK):
        raise WorkerConfigurationError("B2 deletion CA file is not readable")

    raw_url = _required(values, "VERVFY_B2_DELETION_DATABASE_URL")
    try:
        url = make_url(raw_url)
    except (TypeError, ValueError):
        raise WorkerConfigurationError("B2 deletion database URL is invalid") from None

    # Supabase's shared session pooler is the IPv4-compatible route for Render.
    # Normalize the standard URL scheme, but never accept an arbitrary host:
    # pooler mode requires an explicit exact-host allowlist setting.
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")

    expected_host = f"db.{PRODUCTION_PROJECT_REF}.supabase.co"
    configured_pooler_host = values.get(
        "VERVFY_B2_DELETION_POOLER_HOST", ""
    ).strip().lower()
    direct_login = (
        url.host == expected_host
        and url.username == WORKER_ROLE
    )
    session_pooler_login = (
        bool(configured_pooler_host)
        and configured_pooler_host.endswith(".pooler.supabase.com")
        and configured_pooler_host != ".pooler.supabase.com"
        and url.host == configured_pooler_host
        and url.username == f"{WORKER_ROLE}.{PRODUCTION_PROJECT_REF}"
    )
    if (
        url.drivername != "postgresql+psycopg"
        or not (direct_login or session_pooler_login)
        or url.port != 5432
        or url.database != "postgres"
        or not url.password
    ):
        raise WorkerConfigurationError(
            "B2 deletion database URL must use the dedicated direct or allowlisted session-pooler login"
        )
    query = dict(url.query)
    sslrootcert = Path(query.get("sslrootcert", ""))
    if (
        set(query) != {"sslmode", "sslrootcert"}
        or query.get("sslmode") != "verify-full"
        or not sslrootcert.is_absolute()
        or sslrootcert.resolve() != resolved_ca
    ):
        raise WorkerConfigurationError(
            "B2 deletion database URL must verify the configured CA bundle"
        )

    def bounded_int(name, default, low, high):
        raw = values.get(name, str(default)).strip()
        try:
            number = int(raw)
        except (TypeError, ValueError):
            raise WorkerConfigurationError(f"{name} must be an integer") from None
        if not low <= number <= high:
            raise WorkerConfigurationError(f"{name} is outside its permitted range")
        return number

    deletion_key_id = _required(values, "VERVFY_B2_DELETION_KEY_ID")
    deletion_application_key = _required(
        values, "VERVFY_B2_DELETION_APPLICATION_KEY"
    )
    if (
        deletion_key_id == values.get("VERVFY_B2_KEY_ID")
        or deletion_application_key == values.get("VERVFY_B2_APPLICATION_KEY")
    ):
        raise WorkerConfigurationError(
            "B2 deletion credentials must be separate from upload/playback credentials"
        )

    return WorkerConfig(
        database_url=url,
        ca_file=resolved_ca,
        b2_key_id=deletion_key_id,
        b2_application_key=deletion_application_key,
        batch_size=bounded_int("VERVFY_B2_DELETION_BATCH_SIZE", 1, 1, 1),
        lease_seconds=bounded_int("VERVFY_B2_DELETION_LEASE_SECONDS", 600, 600, 900),
        poll_seconds=bounded_int("VERVFY_B2_DELETION_POLL_SECONDS", 30, 5, 300),
    )


class B2AccountDeletionWorker:
    def __init__(self, engine, provider, *, batch_size=1, lease_seconds=600):
        if type(batch_size) is not int or batch_size != 1:
            raise ValueError("B2 deletion worker must claim exactly one object at a time")
        if type(lease_seconds) is not int or not 600 <= lease_seconds <= 900:
            raise ValueError("B2 deletion worker lease must be between 600 and 900 seconds")
        self.engine = engine
        self.provider = provider
        self.batch_size = batch_size
        self.lease_seconds = lease_seconds

    @staticmethod
    def _gate_is_closed(exc: DBAPIError) -> bool:
        original = getattr(exc, "orig", None)
        sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        message = str(original) if original is not None else ""
        return sqlstate == "55000" and "B2 account deletion is disabled" in message

    def _claim(self):
        try:
            with self.engine.begin() as connection:
                return connection.execute(
                    text("""
                        SELECT * FROM vervfy_b2.claim_account_deletion_items(
                            :batch_size,:lease_seconds
                        )
                    """),
                    {
                        "batch_size": self.batch_size,
                        "lease_seconds": self.lease_seconds,
                    },
                ).mappings().all()
        except DBAPIError as exc:
            if self._gate_is_closed(exc):
                return []
            raise

    def _call(self, statement, params):
        with self.engine.begin() as connection:
            connection.execute(text(statement), params)

    def _retry_seconds(self, attempt_count):
        exponent = min(max(int(attempt_count) - 1, 0), 7)
        return min(3600, 30 * (2 ** exponent))

    def _process(self, row):
        request_id = row["request_id"]
        object_id = row["object_id"]
        lease_token = row["lease_token"]
        params = {
            "request_id": request_id,
            "object_id": object_id,
            "lease_token": lease_token,
        }
        target = B2DeletionTarget(
            object_id=UUID(str(object_id)),
            object_key=row["object_key"],
            version_id=row["provider_version_id"],
            size=row["size"],
            digest=row["digest"],
            content_type=row["content_type"],
        )

        # Commit the lease transition before provider I/O. If this fails, do
        # not make a provider request with a stale or unowned lease.
        self._call(
            "SELECT vervfy_b2.mark_account_deletion_deleting("
            ":request_id,:object_id,:lease_token)",
            params,
        )

        try:
            verified = self.provider.delete_and_verify(target)
            if verified is not True:
                raise B2DeletionRetry("B2 absence was not verified")
        except B2DeletionHold as exc:
            reason_code = getattr(exc, "reason_code", "manual_review")
            if not isinstance(reason_code, str) or reason_code not in B2DeletionHold.ALLOWED_REASON_CODES:
                reason_code = "manual_review"
            self._call(
                "SELECT vervfy_b2.hold_account_deletion_item("
                ":request_id,:object_id,:lease_token,:failure_code)",
                {**params, "failure_code": reason_code},
            )
            # Persist and log only an allowlisted code, never exception text,
            # provider responses, URLs, object metadata, or credentials.
            diagnostic_code = getattr(exc, "diagnostic_code", None)
            if not isinstance(diagnostic_code, str) or diagnostic_code not in B2DeletionBoundaryError.ALLOWED_DIAGNOSTIC_CODES:
                diagnostic_code = None
            if diagnostic_code is None:
                log.warning(
                    "B2 deletion item held for manual review (reason_code=%s)",
                    reason_code,
                )
            else:
                log.warning(
                    "B2 deletion item held for manual review (reason_code=%s, boundary_check=%s)",
                    reason_code,
                    diagnostic_code,
                )
            return
        except B2DeletionRetry:
            self._call(
                "SELECT vervfy_b2.retry_account_deletion_item("
                ":request_id,:object_id,:lease_token,'provider_timeout',:retry_seconds)",
                {
                    **params,
                    "retry_seconds": self._retry_seconds(row["attempt_count"]),
                },
            )
            log.warning("B2 deletion item scheduled for retry")
            return
        except B2Error:
            self._call(
                "SELECT vervfy_b2.hold_account_deletion_item("
                ":request_id,:object_id,:lease_token,'manual_review')",
                params,
            )
            log.warning("B2 deletion item held after a boundary validation failure")
            return
        except Exception as exc:  # noqa: BLE001 - persist only a fixed failure category
            self._call(
                "SELECT vervfy_b2.retry_account_deletion_item("
                ":request_id,:object_id,:lease_token,'provider_rejected',:retry_seconds)",
                {
                    **params,
                    "retry_seconds": self._retry_seconds(row["attempt_count"]),
                },
            )
            log.warning(
                "B2 deletion item scheduled for retry (%s)", type(exc).__name__
            )
            return

        # The provider adapter returns only after a complete fresh listing
        # confirms that no version or delete marker remains for this exact key.
        # Both state changes commit together.
        with self.engine.begin() as connection:
            connection.execute(
                text("""
                    SELECT vervfy_b2.mark_account_deletion_verifying(
                        :request_id,:object_id,:lease_token
                    )
                """),
                params,
            )
            connection.execute(
                text("""
                    SELECT vervfy_b2.mark_account_deletion_done(
                        :request_id,:object_id,:lease_token
                    )
                """),
                params,
            )
        log.info("B2 deletion item physically absent and verified")

    def run_once(self) -> int:
        rows = self._claim()
        processed = 0
        for row in rows:
            self._process(row)
            processed += 1
        return processed

    def run_forever(self, poll_seconds=30, stop_event=None):
        """Poll until the host asks this worker to stop.

        The event wait makes shutdown prompt and avoids leaving a sleeping
        worker thread behind during an API lifespan restart.
        """
        if poll_seconds <= 0:
            raise ValueError("poll_seconds must be positive")
        stop_event = stop_event or threading.Event()
        first_successful_poll = True
        while not stop_event.is_set():
            try:
                processed = self.run_once()
                if first_successful_poll:
                    print("B2 deletion worker database poll succeeded", flush=True)
                    first_successful_poll = False
                if processed:
                    log.info("B2 deletion worker processed %d item(s)", processed)
            except SQLAlchemyError as exc:
                log.warning(
                    "B2 deletion worker database operation failed (%s)",
                    type(exc).__name__,
                )
            except Exception as exc:  # noqa: BLE001 - keep worker alive without raw details
                log.warning(
                    "B2 deletion worker iteration failed (%s)",
                    type(exc).__name__,
                )
            stop_event.wait(poll_seconds)


def build_worker(env: Mapping[str, str] | None = None):
    config = load_worker_config(env)
    engine = create_engine(
        config.database_url,
        poolclass=NullPool,
        connect_args={
            "application_name": "vervfy-b2-deletion-worker",
            "connect_timeout": 5,
        },
    )
    client = None
    try:
        with engine.connect() as connection:
            identity = connection.execute(text("""
                SELECT session_user,current_user,current_database()
            """)).one()
        if tuple(identity) != (WORKER_ROLE, WORKER_ROLE, "postgres"):
            raise WorkerConfigurationError(
                "B2 deletion worker database identity is not verified"
            )
        # The worker role intentionally has no direct SELECT access to the
        # gate table. The SECURITY DEFINER claim function is the sole gate
        # authority: when closed it raises the recognized disabled-state
        # error, and _claim treats that as an empty queue. This avoids
        # broadening the worker's table privileges merely for startup checks.
        client = build_b2_deletion_transport(
            config.b2_key_id, config.b2_application_key
        )
        provider = B2DeletionProvider(client)
        worker = B2AccountDeletionWorker(
            engine,
            provider,
            batch_size=config.batch_size,
            lease_seconds=config.lease_seconds,
        )
        return worker, engine, client, config
    except BaseException:
        engine.dispose()
        close = getattr(client, "close", None)
        if callable(close):
            close()
        raise



def check_database_connection(env: Mapping[str, str] | None = None):
    """Verify the dedicated DB login without opening gates or starting a worker.

    This preflight reuses the worker's strict connection configuration checks,
    but deliberately skips B2 client creation and all deletion-gate/queue SQL.
    """
    values = dict(os.environ if env is None else env)
    # Validate a copied environment as enabled; this does not change the
    # process flag or start the worker.
    # The existing config loader also validates the dedicated B2 credential
    # settings. The override is local to this copied mapping; it does not alter
    # the process environment or start the worker.
    values["VERVFY_B2_DELETION_WORKER_ENABLED"] = "1"
    config = load_worker_config(values)
    engine = create_engine(
        config.database_url,
        poolclass=NullPool,
        connect_args={
            "application_name": "vervfy-b2-deletion-db-preflight",
            "connect_timeout": 5,
        },
    )
    try:
        with engine.connect() as connection:
            identity = connection.execute(text(
                "SELECT session_user,current_user,current_database()"
            )).one()
        if tuple(identity) != (WORKER_ROLE, WORKER_ROLE, "postgres"):
            raise WorkerConfigurationError(
                "B2 deletion worker database identity is not verified"
            )
        return tuple(identity)
    finally:
        engine.dispose()

def check_b2_credentials(env: Mapping[str, str] | None = None):
    """Verify the dedicated B2 key's exact scope using authorization only.

    This makes one HTTPS authorization request. It does not list objects,
    create buckets, read object data, or perform any storage mutation.
    """
    values = dict(os.environ if env is None else env)
    # Validate a copied environment as enabled; this does not change the
    # process flag or start the worker.
    values["VERVFY_B2_DELETION_WORKER_ENABLED"] = "1"
    try:
        config = load_worker_config(values)
    except WorkerConfigurationError as exc:
        raise WorkerConfigurationError(
            f"B2 credential configuration validation failed: {exc}"
        ) from None
    credentials = base64.b64encode(
        f"{config.b2_key_id}:{config.b2_application_key}".encode("utf-8")
    ).decode("ascii")
    request = urllib.request.Request(
        "https://api.backblazeb2.com/b2api/v4/b2_authorize_account",
        headers={"Authorization": f"Basic {credentials}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status != 200:
                raise WorkerConfigurationError("B2 authorization was not accepted")
            payload = json.loads(response.read())
    except WorkerConfigurationError:
        raise
    except urllib.error.HTTPError as exc:
        # Only expose the numeric HTTP status; never the provider response body.
        raise WorkerConfigurationError(
            f"B2 authorization endpoint returned HTTP {exc.code}"
        ) from None
    except Exception:
        # Never propagate HTTP bodies, URLs, credentials, or provider details.
        raise WorkerConfigurationError(
            "B2 authorization request failed (network, TLS, or response transport)"
        ) from None

    storage_api = (
        payload.get("apiInfo", {}).get("storageApi", {})
        if isinstance(payload, dict)
        else {}
    )
    allowed = storage_api.get("allowed") if isinstance(storage_api, dict) else None
    if not isinstance(allowed, dict):
        raise WorkerConfigurationError("B2 authorization response has no scoped allowance")
    buckets = allowed.get("buckets")
    capabilities = allowed.get("capabilities")
    if (
        not isinstance(buckets, list)
        or buckets != [
            {"id": "742cde134e212d41a22a0f1a", "name": "vervfy-aiudio"}
        ]
        or allowed.get("namePrefix") != "media/"
        or not isinstance(capabilities, list)
        or set(capabilities) != {"listFiles", "deleteFiles"}
    ):
        raise WorkerConfigurationError(
            "B2 deletion key scope differs from the reviewed bucket, prefix, or capabilities"
        )
    return {
        "bucket": "vervfy-aiudio",
        "prefix": allowed["namePrefix"],
        "capabilities": tuple(sorted(capabilities)),
    }


def main():
    logging.basicConfig(
        level=os.environ.get("VERVFY_B2_DELETION_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        worker, engine, client, config = build_worker()
    except WorkerDisabled:
        log.info("B2 deletion worker remains disabled")
        return
    try:
        worker.run_forever(config.poll_seconds)
    finally:
        engine.dispose()
        close = getattr(client, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    main()
