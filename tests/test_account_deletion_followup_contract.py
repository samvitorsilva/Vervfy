from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_0058_requires_dba_schema_privileges_without_self_granting():
    migration = (
        ROOT / "alembic/versions/0058_storage_cleanup_api_permissions.py"
    ).read_text()

    assert "has_schema_privilege(:owner,'vervfy_storage','CREATE')" in migration
    assert "has_schema_privilege(:owner,'public','CREATE')" in migration
    assert "pg_catalog.pg_has_role(current_user,:owner,'SET')" in migration
    assert "GRANT CREATE ON SCHEMA vervfy_storage" not in migration
    assert "REVOKE CREATE ON SCHEMA vervfy_storage" not in migration


def test_storage_rls_helper_checks_the_storage_api_database_identity():
    migration = (
        ROOT
        / "supabase/migrations/20261227190147_storage_cleanup_api_permissions.sql"
    ).read_text()

    assert "IF current_user <> 'postgres' THEN" in migration
    assert "IF current_user <> 'supabase_admin' THEN" not in migration
    assert "IF session_user <> 'supabase_storage_admin' THEN" in migration
    assert "IF session_user <> 'authenticator' THEN" not in migration
    assert "GRANT USAGE ON SCHEMA public TO supabase_auth_admin" in migration
    assert "SET ROLE supabase_storage_admin" not in migration
    assert "GRANT USAGE ON SCHEMA storage TO vervfy_storage_lifecycle_owner" not in migration
    assert "storage.allow_any_operation(ARRAY[" in migration
    assert "AS RESTRICTIVE" in migration


def test_0058_dba_scripts_pin_revisions_and_revoke_temporary_create():
    preflight = (
        ROOT / "scripts/preflight_0058_storage_cleanup.sql"
    ).read_text()
    postflight = (
        ROOT / "scripts/postflight_0058_storage_cleanup.sql"
    ).read_text()

    assert "current_user <> 'postgres'" in preflight
    assert "0057_b2_account_deletion_outbox" in preflight
    assert "GRANT CREATE ON SCHEMA vervfy_storage" in preflight
    assert "GRANT CREATE ON SCHEMA public" in preflight
    assert "GRANT vervfy_storage_lifecycle_owner TO vervfy_prod_migrator" not in preflight
    assert "persistent 0046 lifecycle-owner SET membership" in preflight
    assert "rolcanlogin AND NOT rolsuper AND NOT rolbypassrls" in preflight

    rollback = (
        ROOT / "scripts/rollback_preflight_0058_storage_cleanup.sql"
    ).read_text()
    assert "0057_b2_account_deletion_outbox" in rollback
    assert "0058 objects exist; do not use prerequisite rollback" in rollback
    assert "REVOKE vervfy_storage_lifecycle_owner FROM vervfy_prod_migrator" not in rollback

    assert "current_user <> 'postgres'" in postflight
    assert "0058_storage_cleanup_api_permissions" in postflight
    assert "REVOKE CREATE ON SCHEMA vervfy_storage" in postflight
    assert "REVOKE CREATE ON SCHEMA public" in postflight
    assert "REVOKE vervfy_storage_lifecycle_owner FROM vervfy_prod_migrator" not in postflight
    assert "Persistent 0046 lifecycle-owner SET membership was altered" in postflight
    assert "Both physical cleanup gates must remain closed" in postflight


def test_production_runner_checks_auth_schema_usage_and_storage_identity():
    runner = (ROOT / "scripts/production_migration.py").read_text()

    assert "'supabase_auth_admin','public','USAGE'" in runner
    assert '"supabase_storage_admin" not in helper' in runner
    assert '"authenticator" in helper' in runner
    assert "0058 requires the DBA schema-privilege preflight" in runner


def test_0057_preflight_and_postflight_preserve_migrator_ownership_capabilities():
    migration = (
        ROOT / "alembic/versions/0057_b2_account_deletion_outbox.py"
    ).read_text()
    preflight = (ROOT / "scripts/preflight_0057_storage_lifecycle.sql").read_text()
    postflight = (ROOT / "scripts/postflight_0057_storage_lifecycle.sql").read_text()

    assert "has_table_privilege(" in migration
    assert "'vervfy_storage.objects','TRIGGER'" in migration
    assert "pg_catalog.pg_has_role(current_user,:owner,'SET')" in migration
    assert "GRANT EXECUTE ON FUNCTION " in migration
    assert "REVOKE EXECUTE ON FUNCTION " in migration

    assert "GRANT TRIGGER ON TABLE vervfy_storage.objects" not in preflight
    assert "GRANT USAGE ON SCHEMA vervfy_storage TO vervfy_prod_migrator" not in preflight
    assert "owns this schema and table" in preflight
    assert "GRANT vervfy_storage_lifecycle_owner TO vervfy_prod_migrator" not in preflight
    assert "persistent 0046 lifecycle-owner SET membership" in preflight

    assert "REVOKE TRIGGER ON TABLE vervfy_storage.objects" not in postflight
    assert "REVOKE USAGE ON SCHEMA vervfy_storage" not in postflight
    assert "REVOKE vervfy_storage_lifecycle_owner FROM vervfy_prod_migrator" not in postflight

    rollback = (ROOT / "scripts/rollback_preflight_0057_storage_lifecycle.sql").read_text()
    assert "REVOKE TRIGGER ON TABLE vervfy_storage.objects" not in rollback
    assert "REVOKE USAGE ON SCHEMA vervfy_storage" not in rollback
    assert "REVOKE DELETE ON TABLE vervfy_storage.recording_claims" in rollback

def test_0057_has_guarded_prerequisite_rollback():
    rollback = (
        ROOT / "scripts/rollback_preflight_0057_storage_lifecycle.sql"
    ).read_text()
    assert "0056_managed_storage_cleanup_gate" in rollback
    assert "0057 objects exist; do not use prerequisite rollback" in rollback
    assert "REVOKE DELETE ON TABLE vervfy_storage.recording_claims" in rollback
