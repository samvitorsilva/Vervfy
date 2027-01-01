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


def _run_check(engine, logger, name, statement, params, predicate, statement_factory):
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

    from scripts.storage_cleanup_worker import (
        _WORKER_PERMISSIONS_SQL,
        _cleanup_database_url,
        _validate_production_binding,
    )

    pool_class = None
    if engine_factory is None:
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        make_engine = create_engine
        pool_class = NullPool
    else:
        make_engine = engine_factory
    make_url = _cleanup_database_url if url_factory is None else url_factory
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
        binding = _validate_production_binding(get_binding())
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
            {
                "namespace_id": binding.namespace_id,
                "environment": binding.environment,
                "endpoint": binding.endpoint,
                "bucket": binding.bucket,
            },
            bool,
            make_statement,
        )
        if not gate.passed:
            return 1

        permissions = _run_check(
            engine,
            output,
            "worker_database_permissions",
            _WORKER_PERMISSIONS_SQL,
            None,
            bool,
            make_statement,
        )
        failed = not permissions.passed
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
