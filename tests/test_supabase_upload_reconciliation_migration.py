from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic/versions/0051_supabase_upload_reconciliation.py"


def test_reconciliation_migration_is_tenant_scoped_and_never_deletes_objects():
    spec = importlib.util.spec_from_file_location(
        "supabase_upload_reconciliation_migration", MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    source = MIGRATION_PATH.read_text(encoding="utf-8")

    assert migration.revision == "0051_supabase_upload_recon"
    assert migration.down_revision == "0050_upload_retry_backoff"
    assert "expected_sha256" in source
    assert "integrity_state='mismatch'" in source
    assert "object.tenant_id=actor" in source
    assert "_has_references(object.path)" in source
    assert "NOT EXISTS(" in source and "claim.object_id=object.id" in source
    assert "interval '10 minutes'" in source
    assert "interval '5 minutes'" in source
    assert "DELETE FROM" not in source.upper()
    with pytest.raises(RuntimeError, match="forward-only"):
        migration.downgrade()


def test_replaced_security_definer_routines_are_regranted_only_to_runtime():
    spec = importlib.util.spec_from_file_location(
        "supabase_upload_reconciliation_migration", MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    source = MIGRATION_PATH.read_text(encoding="utf-8")

    assert migration.REPLACED_FUNCTIONS == (
        "advance_upload(uuid,uuid,text)",
        "complete_recording_storage(text,uuid)",
    )
    assert "REVOKE ALL ON FUNCTION {name} FROM PUBLIC" in source
    assert "REVOKE ALL ON FUNCTION {name} FROM {quote(role)}" in source
    assert "GRANT EXECUTE ON FUNCTION {name} TO {APP_RUNTIME}" in source
    assert "_validate_replaced_function_definitions(bind)" in source
    assert "replaced upload function ACL verification failed" in source
