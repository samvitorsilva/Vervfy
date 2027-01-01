"""Read-only, one-shot diagnostics for the Storage cleanup preflight.

Run explicitly with ``python -m scripts.storage_cleanup_preflight_probe``.
This module never performs Storage cleanup or changes database state.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass

log = logging.getLogger("vervfy.storage_cleanup_preflight_probe")

_SQLSTATE_RE = re.compile(r"^[0-9A-Z]{5}$")


@dataclass(frozen=True)
class ProbeResult:
    passed: bool
    value: object = None


def _sqlstate(exc: Exception) -> str:
    original = getattr(exc, "orig", exc)
    diagnostic = getattr(original, "diag", None)
    candidates = (
        getattr(exc, "sqlstate", None),
        getattr(exc, "pgcode", None),
        getattr(original, "sqlstate", None),
        getattr(original, "pgcode", None),
        getattr(diagnostic, "sqlstate", None),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and _SQLSTATE_RE.fullmatch(candidate):
            return candidate
    return "none"


def _record(logger, name: str, passed: bool, exc: Exception | None = None) -> None:
    status = "success" if passed else "failure"
    exception = type(exc).__name__ if exc is not None else "none"
    state = _sqlstate(exc) if exc is not None else "none"
    message = (
        f"probe={name} status={status} "
        f"exception={exception} sqlstate={state}"
    )
    if passed:
        logger.info(message)
    else:
        logger.warning(message)


def _run_check(
    engine, logger, name, statement, params, predicate, statement_factory
):
    try:
        # A fresh connection and read-only transaction isolate each SQL check.
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            value = connection.execute(
                statement_factory(statement), params or {}
            ).scalar_one()
        passed = predicate(value)
        _record(logger, name, passed)
        return ProbeResult(passed, value)
    except Exception as exc:
        _record(logger, name, False, exc)
        return ProbeResult(False)


def _binding_params(binding):
    return {
        "namespace_id": binding.namespace_id,
        "environment": binding.environment,
        "endpoint": binding.endpoint,
        "bucket": binding.bucket,
    }


def run_probe(
    env=None,
    *,
    engine_factory=None,
    url_factory=None,
    binding_factory=None,
    statement_factory=None,
    logger=None,
) -> int:
    """Run isolated read-only checks; return nonzero if any check fails."""
    values = os.environ if env is None else env
    output = log if logger is None else logger

    if values.get("VERVFY_PHYSICAL_STORAGE_CLEANUP", "").strip() != "0":
        _record(output, "physical_cleanup_disabled", False, RuntimeError())
        return 1
    _record(output, "physical_cleanup_disabled", True)

    pool_class = None
    if engine_factory is None:
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        make_engine = create_engine
        pool_class = NullPool
    else:
        make_engine = engine_factory
    if url_factory is None:
        from scripts.storage_cleanup_worker import _cleanup_database_url

        make_url = _cleanup_database_url
    else:
        make_url = url_factory
    if binding_factory is None:
        from storage_lifecycle import configured_binding

        get_binding = configured_binding
    else:
        get_binding = binding_factory
    if statement_factory is None:
        from sqlalchemy import text

        make_statement = text
    else:
        make_statement = statement_factory

    try:
        database_url = make_url(values)
    except Exception as exc:
        _record(output, "database_url_configuration", False, exc)
        return 1
    _record(output, "database_url_configuration", True)

    try:
        binding = get_binding()
    except Exception as exc:
        _record(output, "storage_binding", False, exc)
        return 1
    _record(output, "storage_binding", True)

    try:
        engine = make_engine(
            database_url,
            poolclass=pool_class,
            connect_args={
                "application_name": "vervfy-storage-cleanup-permission-probe",
                "connect_timeout": 5,
            },
            hide_parameters=True,
        )
    except Exception as exc:
        _record(output, "database_engine_setup", False, exc)
        return 1
    _record(output, "database_engine_setup", True)

    failed = False
    try:
        identity = _run_check(
            engine,
            output,
            "worker_database_identity",
            """
                SELECT session_user='storage_cleanup_worker'
                   AND current_user='storage_cleanup_worker'
                   AND current_database()='postgres'
            """,
            None,
            bool,
            make_statement,
        )
        if not identity.passed:
            return 1

        gate = _run_check(
            engine,
            output,
            "cleanup_gate_closed",
            """
                SELECT NOT vervfy_storage.cleanup_enabled(
                    :namespace_id,:environment,:endpoint,:bucket
                )
            """,
            _binding_params(binding),
            bool,
            make_statement,
        )
        if not gate.passed:
            return 1

        checks = (
            (
                "worker_storage_schema_usage",
                """
                    SELECT COALESCE((
                        SELECT pg_catalog.has_schema_privilege(
                            current_user,n.oid,'USAGE'
                        )
                        FROM pg_catalog.pg_namespace n
                        WHERE n.nspname='storage'
                    ),FALSE)
                """,
                None,
                bool,
            ),
            (
                "worker_public_schema_usage",
                """
                    SELECT COALESCE((
                        SELECT pg_catalog.has_schema_privilege(
                            current_user,n.oid,'USAGE'
                        )
                        FROM pg_catalog.pg_namespace n
                        WHERE n.nspname='public'
                    ),FALSE)
                """,
                None,
                bool,
            ),
            (
                "storage_objects_regclass_resolution",
                "SELECT 'storage.objects'::regclass IS NOT NULL",
                None,
                bool,
            ),
            (
                "authenticated_storage_schema_usage",
                "SELECT pg_catalog.has_schema_privilege('authenticated','storage','USAGE')",
                None,
                bool,
            ),
            (
                "authenticated_objects_select_text",
                "SELECT pg_catalog.has_table_privilege('authenticated','storage.objects','SELECT')",
                None,
                bool,
            ),
            (
                "authenticated_objects_delete_text",
                "SELECT pg_catalog.has_table_privilege('authenticated','storage.objects','DELETE')",
                None,
                bool,
            ),
            (
                "storage_objects_catalog_oid",
                """
                    SELECT (
                        SELECT c.oid
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='storage' AND c.relname='objects'
                    )
                """,
                None,
                lambda value: value is not None,
            ),
        )

        values_by_name = {}
        for name, statement, params, predicate in checks:
            result = _run_check(
                engine,
                output,
                name,
                statement,
                params,
                predicate,
                make_statement,
            )
            values_by_name[name] = result.value
            failed = failed or not result.passed

        relation_oid = values_by_name["storage_objects_catalog_oid"]
        oid_checks = (
            (
                "authenticated_objects_select_oid",
                """
                    SELECT pg_catalog.has_table_privilege(
                        'authenticated',CAST(:relation_oid AS oid),'SELECT'
                    )
                """,
                {"relation_oid": relation_oid},
            ),
            (
                "authenticated_objects_delete_oid",
                """
                    SELECT pg_catalog.has_table_privilege(
                        'authenticated',CAST(:relation_oid AS oid),'DELETE'
                    )
                """,
                {"relation_oid": relation_oid},
            ),
        )
        for name, statement, params in oid_checks:
            result = _run_check(
                engine, output, name, statement, params, bool, make_statement
            )
            failed = failed or not result.passed

        remaining_checks = (
            (
                "storage_objects_rls_enabled",
                """
                    SELECT COALESCE((
                        SELECT c.relrowsecurity
                        FROM pg_catalog.pg_class c
                        WHERE c.oid=CAST(:relation_oid AS oid)
                    ),FALSE)
                """,
                {"relation_oid": relation_oid},
            ),
            (
                "scoped_select_policy_exists",
                """
                    SELECT EXISTS (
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
                    )
                """,
                None,
            ),
            (
                "scoped_delete_policy_exists",
                """
                    SELECT EXISTS (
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
                    )
                """,
                None,
            ),
            (
                "scoped_restrictive_policy_exists",
                """
                    SELECT EXISTS (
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
                    )
                """,
                None,
            ),
        )
        for name, statement, params in remaining_checks:
            result = _run_check(
                engine, output, name, statement, params, bool, make_statement
            )
            failed = failed or not result.passed

        function_checks = (
            (
                "authenticated_helper_execute_text",
                """
                    SELECT pg_catalog.has_function_privilege(
                        'authenticated',
                        'public.vervfy_storage_cleanup_object_delete_allowed(text,text)',
                        'EXECUTE'
                    )
                """,
                None,
            ),
            (
                "auth_hook_execute_text",
                """
                    SELECT pg_catalog.has_function_privilege(
                        'supabase_auth_admin',
                        'public.vervfy_storage_cleanup_access_token_hook(jsonb)',
                        'EXECUTE'
                    )
                """,
                None,
            ),
        )
        for name, statement, params in function_checks:
            result = _run_check(
                engine, output, name, statement, params, bool, make_statement
            )
            failed = failed or not result.passed

        function_oids = (
            (
                "authenticated_helper_function_oid",
                {"function_name": "vervfy_storage_cleanup_object_delete_allowed",
                 "argument_types": "text text"},
            ),
            (
                "auth_hook_function_oid",
                {"function_name": "vervfy_storage_cleanup_access_token_hook",
                 "argument_types": "jsonb"},
            ),
        )
        for oid_name, params in function_oids:
            result = _run_check(
                engine,
                output,
                oid_name,
                """
                    SELECT (
                        SELECT p.oid
                        FROM pg_catalog.pg_proc p
                        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
                        WHERE n.nspname='public'
                          AND p.proname=:function_name
                          AND pg_catalog.oidvectortypes(p.proargtypes)=:argument_types
                    )
                """,
                params,
                lambda value: value is not None,
                make_statement,
            )
            failed = failed or not result.passed
            function_oid = result.value

            if oid_name == "authenticated_helper_function_oid":
                role = "authenticated"
                privilege_name = "authenticated_helper_execute_oid"
            else:
                role = "supabase_auth_admin"
                privilege_name = "auth_hook_execute_oid"
            permission = _run_check(
                engine,
                output,
                privilege_name,
                """
                    SELECT pg_catalog.has_function_privilege(
                        CAST(:role_name AS name),
                        CAST(:function_oid AS oid),
                        'EXECUTE'
                    )
                """,
                {"role_name": role, "function_oid": function_oid},
                bool,
                make_statement,
            )
            failed = failed or not permission.passed
    finally:
        try:
            engine.dispose()
        except Exception as exc:
            _record(output, "database_engine_disposal", False, exc)
            failed = True

    return 1 if failed else 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return run_probe()


if __name__ == "__main__":
    raise SystemExit(main())
