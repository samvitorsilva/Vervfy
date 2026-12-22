from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import upload_queue

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic/versions/0049_upload_queue_reconciliation.py"
RETRY_MIGRATION_PATH = ROOT / "alembic/versions/0050_upload_retry_backoff.py"
WORKER_PRIVILEGES_MIGRATION_PATH = (
    ROOT / "alembic/versions/0053_upload_job_worker_privileges.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location(
        "upload_queue_reconciliation_migration", MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reconciliation_migration_is_linear_and_uses_database_leases():
    migration = _migration()
    source = MIGRATION_PATH.read_text(encoding="utf-8")

    assert migration.revision == "0049_upload_queue_reconciliation"
    assert migration.down_revision == "0048_track_cover_cache_reader"
    assert "FOR UPDATE SKIP LOCKED" in source
    assert "job.status IN ('pending','processing')" in source
    assert "job.status='completed' AND job.cover_data IS NOT NULL" in source
    assert "job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp())" in source
    assert "CREATE POLICY upload_jobs_reconciliation ON public.upload_jobs" in source
    assert "FOR UPDATE TO {OWNER} USING (true) WITH CHECK (true)" in source
    assert "CREATE POLICY upload_jobs_reconciliation_select ON public.upload_jobs" in source
    assert "FOR SELECT TO {OWNER} USING (true)" in source
    assert "GRANT EXECUTE ON FUNCTION {signature} TO {WORKER}" in source
    assert "REVOKE ALL ON FUNCTION {signature} FROM PUBLIC,{exposed}" in source


def test_worker_database_url_uses_separate_restricted_login(monkeypatch):
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "development")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://app_runtime:runtime-secret@db.example.test:5432/vervfy",
    )
    monkeypatch.setenv(
        "VERVFY_UPLOAD_WORKER_DATABASE_URL",
        "postgresql://storage_cleanup_worker:worker-secret@db.example.test:5432/vervfy",
    )

    url = upload_queue._worker_database_url()

    assert url.drivername == "postgresql+psycopg"
    assert url.username == "storage_cleanup_worker"
    assert url.host == "db.example.test"
    assert url.query["connect_timeout"] == "5"


def test_worker_database_url_rejects_application_login(monkeypatch):
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "development")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://app_runtime:runtime-secret@db.example.test:5432/vervfy",
    )
    monkeypatch.setenv(
        "VERVFY_UPLOAD_WORKER_DATABASE_URL",
        "postgresql://app_runtime:runtime-secret@db.example.test:5432/vervfy",
    )

    with pytest.raises(RuntimeError, match="dedicated storage_cleanup_worker"):
        upload_queue._worker_database_url()


def test_retry_backoff_migration_is_additive_and_keeps_fenced_claims():
    spec = importlib.util.spec_from_file_location(
        "upload_retry_backoff_migration", RETRY_MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    source = RETRY_MIGRATION_PATH.read_text(encoding="utf-8")

    assert migration.revision == "0050_upload_retry_backoff"
    assert migration.down_revision == "0049_upload_queue_reconciliation"
    assert "retry_not_before" in source
    assert "FOR UPDATE SKIP LOCKED" in source
    assert "queue_lease_token=pg_catalog.gen_random_uuid()" in source
    assert "retry_not_before=NULL" in source
    assert "GRANT SELECT(retry_not_before),UPDATE(retry_not_before)" in source
    with pytest.raises(RuntimeError, match="forward-only"):
        migration.downgrade()


def test_0053_non_postgresql_upgrade_exits_without_database_operations():
    spec = importlib.util.spec_from_file_location(
        "upload_job_worker_privileges_migration",
        WORKER_PRIVILEGES_MIGRATION_PATH,
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    with (
        patch.object(migration.op, "get_bind", return_value=bind),
        patch.object(migration.op, "execute") as execute,
    ):
        migration.upgrade()
    execute.assert_not_called()
    with pytest.raises(RuntimeError, match="forward-only"):
        migration.downgrade()
