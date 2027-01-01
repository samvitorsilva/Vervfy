"""One-shot, lease-fenced managed Storage cleanup worker.

The worker remains opt-in and requires a separately reviewed database grant and
cleanup-gate activation. A claim is committed before provider I/O; completion/retry
uses a fresh transaction and the claim token.
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker

log = logging.getLogger("vervfy.storage_cleanup_worker")

from scripts.production_migration import PRODUCTION_PROJECT_REF

FAILURE_CODES = {
    "storage_unavailable",
    "storage_timeout",
    "storage_ambiguous",
    "storage_rejected",
    "storage_unknown",
}


_BLOCKED_PG_ENVIRONMENT_NAMES = (
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER",
    "PGPASSWORD", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE",
    "PGSSLMODE", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY",
    "PGSSLCRL", "PGSSLCRLDIR", "PGTARGETSESSIONATTRS",
)


def _blocked_pg_environment_names(env=None):
    """Return names only; never expose inherited PostgreSQL environment values."""
    values = os.environ if env is None else env
    return tuple(
        name for name in _BLOCKED_PG_ENVIRONMENT_NAMES
        if values.get(name, "").strip()
    )


def _cleanup_database_url(env=None, diagnostic=None):
    """Require a dedicated production login and verified TLS on an approved route.

    Render's outbound network is IPv4-only. Supabase direct database endpoints
    are IPv6-only on projects without the IPv4 add-on, so production may use
    the explicitly allowlisted shared session-pooler host on port 5432.
    """
    values = os.environ if env is None else env

    def fail(check, message):
        if diagnostic is not None:
            diagnostic(check)
        raise RuntimeError(message)
    blocked_names = _blocked_pg_environment_names(values)
    if blocked_names:
        fail(
            "blocked_postgres_environment",
            f"Unset {blocked_names[0]}; use the dedicated cleanup database URL",
        )
    raw_url = values.get("VERVFY_STORAGE_CLEANUP_DATABASE_URL", "").strip()
    if not raw_url:
        fail("dedicated_database_url_missing", "VERVFY_STORAGE_CLEANUP_DATABASE_URL is required")
    try:
        worker_url = make_url(raw_url)
    except (ArgumentError, TypeError, ValueError):
        fail("database_url_parse", "Storage cleanup database configuration is invalid")

    if worker_url.drivername == "postgresql":
        worker_url = worker_url.set(drivername="postgresql+psycopg")
    expected_host = f"db.{PRODUCTION_PROJECT_REF}.supabase.co"
    configured_pooler_host = values.get(
        "VERVFY_STORAGE_CLEANUP_POOLER_HOST", ""
    ).strip().lower()
    direct_login = (
        worker_url.host == expected_host
        and worker_url.username == "storage_cleanup_worker"
    )
    session_pooler_login = (
        bool(configured_pooler_host)
        and configured_pooler_host.endswith(".pooler.supabase.com")
        and configured_pooler_host != ".pooler.supabase.com"
        and worker_url.host == configured_pooler_host
        and worker_url.username == f"storage_cleanup_worker.{PRODUCTION_PROJECT_REF}"
    )
    if (
        values.get("VERVFY_ENVIRONMENT", "").strip() != "production"
        or worker_url.drivername != "postgresql+psycopg"
        or not (direct_login or session_pooler_login)
        or worker_url.port != 5432
        or worker_url.database != "postgres"
        or not worker_url.password
    ):
        fail(
            "database_url_identity",
            "Storage cleanup database must use the dedicated direct or allowlisted session-pooler production login",
        )

    ca_path = Path(values.get("VERVFY_STORAGE_CLEANUP_CA_FILE", "").strip())
    if not ca_path.is_absolute():
        fail("ca_path_not_absolute", "Storage cleanup CA file must be an absolute path")
    try:
        ca_path = ca_path.resolve(strict=True)
    except OSError:
        fail("ca_file_unavailable", "Storage cleanup CA file is unavailable")
    if not ca_path.is_file() or not os.access(ca_path, os.R_OK):
        fail("ca_file_not_readable", "Storage cleanup CA file is not readable")

    query = dict(worker_url.query)
    if set(query) - {"sslmode", "sslrootcert", "gssencmode", "connect_timeout"}:
        fail("database_url_options", "Storage cleanup database URL has unsupported options")
    if query.get("sslmode") != "verify-full":
        fail("tls_sslmode", "Storage cleanup database TLS mode must be verify-full")
    url_ca_value = query.get("sslrootcert", "")
    url_ca_path = Path(url_ca_value)
    if not url_ca_path.is_absolute():
        fail("tls_ca_path_mismatch", "Storage cleanup database CA path must be absolute")
    try:
        url_ca_path = url_ca_path.resolve(strict=True)
    except OSError:
        fail("tls_ca_path_mismatch", "Storage cleanup database CA path is unavailable")
    if url_ca_path != ca_path:
        fail("tls_ca_path_mismatch", "Storage cleanup database CA path does not match the configured certificate")
    if query.get("gssencmode", "disable") != "disable":
        fail("tls_gssencmode", "Storage cleanup database GSS encryption must be disabled")
    query.update(
        sslmode="verify-full",
        sslrootcert=str(ca_path),
        gssencmode="disable",
        connect_timeout="5",
    )
    return worker_url.set(query=query)


def build_worker(env=None):
    """Build isolated resources only after the explicit production opt-in."""
    values = os.environ if env is None else env
    if values.get("VERVFY_PHYSICAL_STORAGE_CLEANUP", "").strip() != "1":
        raise RuntimeError("Physical storage cleanup is disabled")
    if values.get("VERVFY_ENVIRONMENT", "").strip() != "production":
        raise RuntimeError("Physical storage cleanup is production-only")

    api_key = (
        values.get("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "").strip()
        or values.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
        or values.get("SUPABASE_ANON_KEY", "").strip()
    )
    if (
        not api_key
        or api_key.startswith("sb_secret_")
        or api_key == values.get("SUPABASE_SERVICE_KEY", "").strip()
        or api_key == values.get("SUPABASE_SECRET_KEY", "").strip()
    ):
        raise RuntimeError(
            "A non-privileged Supabase project API key is required for Storage cleanup"
        )

    auth_email = values.get("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "").strip()
    auth_password = values.get("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "")
    auth_user_id = values.get("VERVFY_STORAGE_CLEANUP_AUTH_USER_ID", "").strip()
    if not auth_email or not auth_password:
        raise RuntimeError("A dedicated Supabase cleanup Auth account is required")
    try:
        auth_user_id = str(uuid.UUID(auth_user_id))
    except (TypeError, ValueError, AttributeError):
        raise RuntimeError("The cleanup Auth user ID must be a UUID") from None

    poll_raw = values.get("VERVFY_STORAGE_CLEANUP_POLL_SECONDS", "60").strip()
    try:
        poll_seconds = int(poll_raw)
    except ValueError:
        raise RuntimeError("Storage cleanup poll interval must be an integer") from None
    if not 10 <= poll_seconds <= 600:
        raise RuntimeError("Storage cleanup poll interval is outside its permitted range")

    from storage_lifecycle import configured_binding, SupabaseStorageDeletionAdapter

    database_url = _cleanup_database_url(values)
    binding = configured_binding()
    engine = create_engine(
        database_url,
        poolclass=NullPool,
        connect_args={"application_name": "vervfy-storage-cleanup-worker", "connect_timeout": 5},
        hide_parameters=True,
    )
    stage = "database_connection"
    try:
        with engine.connect() as connection:
            stage = "database_identity"
            identity = connection.execute(text("""
                SELECT session_user,current_user,current_database()
            """)).one()
            stage = "cleanup_gate"
            enabled = connection.execute(text("""
                SELECT vervfy_storage.cleanup_enabled(
                    :namespace_id,:environment,:endpoint,:bucket
                )
            """), {
                "namespace_id": binding.namespace_id,
                "environment": binding.environment,
                "endpoint": binding.endpoint,
                "bucket": binding.bucket,
            }).scalar_one()
            stage = "storage_permissions"
            api_access = connection.execute(text("""
                SELECT
                    pg_catalog.has_schema_privilege(
                        'authenticated','storage','USAGE'
                    ) AS authenticated_storage_usage,
                    pg_catalog.has_table_privilege(
                        'authenticated','storage.objects','SELECT'
                    ) AS authenticated_objects_select,
                    pg_catalog.has_table_privilege(
                        'authenticated','storage.objects','DELETE'
                    ) AS authenticated_objects_delete,
                    c.relrowsecurity AS rls_enabled,
                    EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_policies p
                        WHERE p.schemaname='storage'
                          AND p.tablename='objects'
                          AND p.policyname='storage_cleanup_worker_select_managed'
                          AND p.cmd='SELECT'
                          AND p.roles::text[] @> ARRAY['authenticated']::text[]
                          AND p.qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
                          AND p.qual ILIKE '%allow_any_operation%'
                          AND p.qual ILIKE '%delete_many%'
                          AND p.qual ILIKE '%get_authenticated_info%'
                    ) AS scoped_select_policy,
                    EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_policies p
                        WHERE p.schemaname='storage'
                          AND p.tablename='objects'
                          AND p.policyname='storage_cleanup_worker_delete_managed'
                          AND p.cmd='DELETE'
                          AND p.roles::text[] @> ARRAY['authenticated']::text[]
                          AND p.qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
                          AND p.qual ILIKE '%allow_only_operation%'
                          AND p.qual ILIKE '%delete_many%'
                    ) AS scoped_delete_policy,
                    EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_policies p
                        WHERE p.schemaname='storage'
                          AND p.tablename='objects'
                          AND p.policyname='storage_cleanup_identity_restrict_all'
                          AND p.cmd='ALL'
                          AND p.permissive='RESTRICTIVE'
                          AND p.roles::text[] @> ARRAY['authenticated']::text[]
                          AND p.qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
                          AND p.qual ILIKE '%user_role%'
                          AND p.with_check ILIKE '%user_role%'
                    ) AS scoped_restrictive_policy,
                    pg_catalog.has_function_privilege(
                        'authenticated',
                        'public.vervfy_storage_cleanup_object_delete_allowed(text,text)',
                        'EXECUTE'
                    ) AS authenticated_helper_execute,
                    pg_catalog.has_function_privilege(
                        'supabase_auth_admin',
                        'public.vervfy_storage_cleanup_access_token_hook(jsonb)',
                        'EXECUTE'
                    ) AS auth_hook_execute
                FROM pg_catalog.pg_class c
                WHERE c.oid='storage.objects'::regclass
            """)).mappings().one()
        if tuple(identity) != ("storage_cleanup_worker", "storage_cleanup_worker", "postgres"):
            raise RuntimeError("Storage cleanup database identity is not verified")
        if enabled is not True:
            raise RuntimeError("Managed Storage cleanup gate must be installed and enabled")
        if not all(api_access.values()):
            raise RuntimeError(
                "Supabase Storage API role, table grants, RLS, or scoped SELECT/DELETE policies are incomplete"
            )
        sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        storage = SupabaseStorageDeletionAdapter(
            binding,
            api_key=api_key,
            auth_email=auth_email,
            auth_password=auth_password,
            auth_user_id=auth_user_id,
        )
        # Fail startup unless Auth issues the allowlisted, short-lived identity.
        storage.token_provider.get_access_token()
        worker = CleanupWorker(sessions, binding, storage)
        return worker, engine, poll_seconds
    except BaseException:
        engine.dispose()
        raise


def _preflight_stage(stage, operation):
    try:
        return operation()
    except Exception as exc:
        _log_preflight_failure(stage, exc)
        raise RuntimeError(
            f"Supabase cleanup preflight stage failed: {stage} ({type(exc).__name__})"
        ) from None


def _log_preflight_failure(stage, exc):
    original = getattr(exc, "orig", None)
    diagnostic = getattr(original, "diag", None)
    sqlstate = (
        getattr(exc, "sqlstate", None)
        or getattr(exc, "pgcode", None)
        or getattr(original, "sqlstate", None)
        or getattr(original, "pgcode", None)
        or getattr(diagnostic, "sqlstate", None)
    )
    if (
        not isinstance(sqlstate, str)
        or len(sqlstate) != 5
        or not sqlstate.isascii()
        or not sqlstate.isalnum()
    ):
        sqlstate = "unavailable"
    log.error(
        "Supabase cleanup preflight failed: stage=%s exception=%s sqlstate=%s",
        stage,
        type(exc).__name__,
        sqlstate,
    )


def preflight_configuration(env=None):
    """Verify Supabase cleanup prerequisites without claiming or deleting jobs.

    This preflight is only permitted while the physical-cleanup flag and the
    database cleanup gate are both OFF. It performs database metadata reads
    and an Auth token validation, then closes all resources.
    """
    values = os.environ if env is None else env

    def require(condition, message):
        if not condition:
            raise RuntimeError(message)

    _preflight_stage(
        "safety_configuration",
        lambda: require(
            values.get("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0").strip() == "0",
            "Read-only preflight requires physical cleanup flag 0",
        ),
    )
    _preflight_stage(
        "environment_configuration",
        lambda: require(
            values.get("VERVFY_ENVIRONMENT", "").strip() == "production",
            "Physical storage cleanup is production-only",
        ),
    )

    api_key = values.get("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "").strip()
    _preflight_stage(
        "project_api_key_configuration",
        lambda: require(
            bool(api_key)
            and not api_key.startswith("sb_secret_")
            and api_key != values.get("SUPABASE_SERVICE_KEY", "").strip()
            and api_key != values.get("SUPABASE_SECRET_KEY", "").strip(),
            "A non-privileged Supabase project API key is required",
        ),
    )
    auth_email = values.get("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "").strip()
    auth_password = values.get("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "")
    auth_user_id = _preflight_stage(
        "auth_identity_configuration",
        lambda: str(uuid.UUID(values.get("VERVFY_STORAGE_CLEANUP_AUTH_USER_ID", "").strip())),
    )
    _preflight_stage(
        "auth_account_configuration",
        lambda: require(
            bool(auth_email and auth_password),
            "A dedicated Supabase cleanup Auth account is required",
        ),
    )

    storage_module = _preflight_stage(
        "storage_module_setup",
        lambda: __import__(
            "storage_lifecycle",
            fromlist=["configured_binding", "SupabaseStorageDeletionAdapter"],
        ),
    )
    configured_binding = storage_module.configured_binding
    SupabaseStorageDeletionAdapter = storage_module.SupabaseStorageDeletionAdapter

    blocked_pg_names = _preflight_stage(
        "database_environment_configuration",
        lambda: _blocked_pg_environment_names(values),
    )
    if blocked_pg_names:
        log.warning(
            "Supabase cleanup preflight blocked by PostgreSQL environment variable names: %s",
            ",".join(blocked_pg_names),
        )
    database_url = _preflight_stage(
        "database_configuration",
        lambda: _cleanup_database_url(
            values,
            diagnostic=lambda check: log.warning(
                "Supabase cleanup database configuration check failed: %s", check
            ),
        ),
    )
    binding = _preflight_stage("storage_binding", configured_binding)
    engine = _preflight_stage("database_engine", lambda: create_engine(
        database_url,
        poolclass=NullPool,
        connect_args={"application_name": "vervfy-storage-cleanup-preflight", "connect_timeout": 5},
        hide_parameters=True,
    ))
    stage = "database_connection"
    try:
        with engine.connect() as connection:
            stage = "database_identity"
            identity = connection.execute(text("""
                SELECT session_user,current_user,current_database()
            """)).one()
            stage = "cleanup_gate"
            enabled = connection.execute(text("""
                SELECT vervfy_storage.cleanup_enabled(
                    :namespace_id,:environment,:endpoint,:bucket
                )
            """), {
                "namespace_id": binding.namespace_id,
                "environment": binding.environment,
                "endpoint": binding.endpoint,
                "bucket": binding.bucket,
            }).scalar_one()
            stage = "storage_permissions"
            api_access = connection.execute(text("""
                SELECT
                    pg_catalog.has_schema_privilege(
                        'authenticated','storage','USAGE'
                    ) AS authenticated_storage_usage,
                    pg_catalog.has_table_privilege(
                        'authenticated','storage.objects','SELECT'
                    ) AS authenticated_objects_select,
                    pg_catalog.has_table_privilege(
                        'authenticated','storage.objects','DELETE'
                    ) AS authenticated_objects_delete,
                    c.relrowsecurity AS rls_enabled,
                    EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_policies p
                        WHERE p.schemaname='storage'
                          AND p.tablename='objects'
                          AND p.policyname='storage_cleanup_worker_select_managed'
                          AND p.cmd='SELECT'
                          AND p.roles::text[] @> ARRAY['authenticated']::text[]
                          AND p.qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
                          AND p.qual ILIKE '%allow_any_operation%'
                          AND p.qual ILIKE '%delete_many%'
                          AND p.qual ILIKE '%get_authenticated_info%'
                    ) AS scoped_select_policy,
                    EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_policies p
                        WHERE p.schemaname='storage'
                          AND p.tablename='objects'
                          AND p.policyname='storage_cleanup_worker_delete_managed'
                          AND p.cmd='DELETE'
                          AND p.roles::text[] @> ARRAY['authenticated']::text[]
                          AND p.qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
                          AND p.qual ILIKE '%allow_only_operation%'
                          AND p.qual ILIKE '%delete_many%'
                    ) AS scoped_delete_policy,
                    EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_policies p
                        WHERE p.schemaname='storage'
                          AND p.tablename='objects'
                          AND p.policyname='storage_cleanup_identity_restrict_all'
                          AND p.cmd='ALL'
                          AND p.permissive='RESTRICTIVE'
                          AND p.roles::text[] @> ARRAY['authenticated']::text[]
                          AND p.qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
                          AND p.qual ILIKE '%user_role%'
                          AND p.with_check ILIKE '%user_role%'
                    ) AS scoped_restrictive_policy,
                    pg_catalog.has_function_privilege(
                        'authenticated',
                        'public.vervfy_storage_cleanup_object_delete_allowed(text,text)',
                        'EXECUTE'
                    ) AS authenticated_helper_execute,
                    pg_catalog.has_function_privilege(
                        'supabase_auth_admin',
                        'public.vervfy_storage_cleanup_access_token_hook(jsonb)',
                        'EXECUTE'
                    ) AS auth_hook_execute
                FROM pg_catalog.pg_class c
                WHERE c.oid='storage.objects'::regclass
            """)).mappings().one()
        stage = "database_identity"
        if tuple(identity) != ("storage_cleanup_worker", "storage_cleanup_worker", "postgres"):
            raise RuntimeError("Storage cleanup database identity is not verified")
        if enabled is not False:
            raise RuntimeError("Read-only preflight requires the managed Storage cleanup gate to be OFF")
        failed_checks = sorted(
            name for name, passed in api_access.items() if passed is not True
        )
        if failed_checks:
            allowed_checks = {
                "authenticated_storage_usage",
                "authenticated_objects_select",
                "authenticated_objects_delete",
                "rls_enabled",
                "scoped_select_policy",
                "scoped_delete_policy",
                "scoped_restrictive_policy",
                "authenticated_helper_execute",
                "auth_hook_execute",
            }
            safe_checks = [name for name in failed_checks if name in allowed_checks]
            raise RuntimeError(
                "Supabase Storage permission checks failed: "
                + (",".join(safe_checks) if safe_checks else "unknown")
            )

        stage = "auth_adapter_setup"
        storage = SupabaseStorageDeletionAdapter(
            binding,
            api_key=api_key,
            auth_email=auth_email,
            auth_password=auth_password,
            auth_user_id=auth_user_id,
        )
        stage = "auth_token_validation"
        storage.token_provider.get_access_token()
        return {
            "database_identity_verified": True,
            "cleanup_gate_off": True,
            "storage_permissions_verified": True,
            "auth_identity_verified": True,
            "read_only": True,
        }
    except Exception as exc:
        _log_preflight_failure(stage, exc)
        if type(exc) is RuntimeError and str(exc).startswith(
            "Supabase Storage permission checks failed: "
        ):
            raise
        raise RuntimeError(
            f"Supabase cleanup preflight stage failed: {stage} ({type(exc).__name__})"
        ) from None
    finally:
        try:
            engine.dispose()
        except Exception as exc:
            _log_preflight_failure("resource_cleanup", exc)
            raise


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

        # Refresh/validate the provider identity before leasing work. A token
        # refresh must never consume the short database cleanup lease.
        prepare = getattr(self.storage, "prepare", None)
        if callable(prepare):
            prepare()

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
    import sys

    if sys.argv[1:] == ["--preflight"]:
        result = preflight_configuration()
        log.info("Supabase cleanup read-only preflight passed: %s", result)
        return
    if sys.argv[1:]:
        raise SystemExit("Usage: python -m scripts.storage_cleanup_worker [--preflight]")
    worker, engine, _poll_seconds = build_worker()
    try:
        processed = worker.run_once()
        log.info("Cleanup one-shot finished (processed=%s)", processed)
    finally:
        engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
