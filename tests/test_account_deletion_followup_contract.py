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


def test_0063_to_0067_runbook_separates_owner_grants_from_dba_memberships():
    runbook = (
        ROOT / "docs/b2-deletion-worker-provisioning.md"
    ).read_text(encoding="utf-8")

    assert "as schema owner, it may grant and revoke `CREATE`" in runbook
    assert "Only a DBA may add temporary SET-only memberships" in runbook
    assert "GRANT CREATE ON SCHEMA vervfy_storage" in runbook
    assert "GRANT CREATE ON SCHEMA vervfy_b2" in runbook
    assert "GRANT <quoted_owner_role> TO vervfy_prod_migrator" in runbook
    assert "REVOKE CREATE ON SCHEMA vervfy_storage" in runbook
    assert "REVOKE CREATE ON SCHEMA vervfy_b2" in runbook
    assert "REVOKE <quoted_owner_role> FROM vervfy_prod_migrator" in runbook
    assert "pg_catalog.aclexplode" in runbook
    assert "Both effective CREATE results must be false" in runbook
    assert "`0067_auditable_account_cleanup_holds`" in runbook
    assert "unrecorded_hold_reason" in runbook
    assert "does not guess at their historical cause" in runbook.replace(
        "\n", " "
    )


def test_worker_runbook_matches_api_lifespan_deployment():
    runbook = (
        ROOT / "docs/b2-deletion-worker-provisioning.md"
    ).read_text(encoding="utf-8")
    runtime = (ROOT / "account_deletion_runtime.py").read_text(encoding="utf-8")
    server = (ROOT / "server.py").read_text(encoding="utf-8")

    assert "Both physical-deletion workers are managed by `AccountDeletionRuntime`" in runbook
    assert "not as separate Render service types" in runbook.replace(
        "\n", " "
    )
    assert "VERVFY_PHYSICAL_STORAGE_CLEANUP=1" in runbook
    assert "VERVFY_B2_DELETION_WORKER_ENABLED=1" in runbook
    assert 'from account_deletion_runtime import AccountDeletionRuntime' in server
    assert 'for flag in (' in runtime
    assert '"VERVFY_B2_DELETION_WORKER_ENABLED"' in runtime
    assert '"VERVFY_PHYSICAL_STORAGE_CLEANUP"' in runtime


def test_0064_blocks_owner_a_before_either_storage_outbox_is_written():
    migration_path = (
        ROOT / "alembic/versions/0064_protect_owner_a_account_deletion.py"
    )
    migration = migration_path.read_text(encoding="utf-8")
    owner_a = "9db0e131461940ec9d3fc22654e13346"
    maintainer = "b9bebd0b06e541d6889224e6e9fb88a6"

    assert f'OWNER_A = "{owner_a}"' in migration
    assert f'PROTECTED_OWNER = "{maintainer}"' in migration
    supabase_guard = migration.index("IF actor='{OWNER_A}' THEN")
    supabase_enqueue = migration.index("INSERT INTO vervfy_storage.cleanup_jobs")
    b2_guard = migration.index("IF OLD.id='{OWNER_A}' THEN")
    b2_enqueue = migration.index(
        "INSERT INTO vervfy_b2.account_deletion_requests"
    )
    assert supabase_guard < supabase_enqueue
    assert b2_guard < b2_enqueue
    assert owner_a in (ROOT / "account_deletion.py").read_text(encoding="utf-8")
    assert "IF OLD.id IN ('{PROTECTED_OWNER}','{OWNER_A}')" in migration
    assert "PROTECTED_OWNER" in migration
    assert "b2_protect_maintainer_account" in migration


def test_0064_preserves_closed_physical_cleanup_gates():
    migration = (
        ROOT / "alembic/versions/0064_protect_owner_a_account_deletion.py"
    ).read_text(encoding="utf-8")

    assert "if _read_physical_gates(bind) != (False, False)" in migration
    assert "UPDATE vervfy_storage.cleanup_gate" not in migration
    assert "UPDATE vervfy_b2.account_deletion_gate" not in migration


def test_0065_blocks_maintainer_and_owner_a_in_the_supabase_queue_function():
    migration = (
        ROOT / "alembic/versions/0065_protect_maintainer_storage_queue.py"
    ).read_text(encoding="utf-8")
    maintainer = "b9bebd0b06e541d6889224e6e9fb88a6"
    owner_a = "9db0e131461940ec9d3fc22654e13346"

    guard = "IF actor IN ('{PROTECTED_OWNER}','{OWNER_A}') THEN"
    assert guard in migration
    assert f'PROTECTED_OWNER = "{maintainer}"' in migration
    assert f'OWNER_A = "{owner_a}"' in migration
    assert migration.index(guard) < migration.index(
        "INSERT INTO vervfy_storage.cleanup_jobs"
    )
    assert "0064_protect_owner_a_account_deletion" in migration
    assert "pg_has_role(current_user,:role,'SET')" in migration
    assert "has_schema_privilege(" in migration
    assert "if _read_physical_gates(bind) != (False, False)" in migration
    assert "UPDATE vervfy_storage.cleanup_gate" not in migration
    assert "UPDATE vervfy_b2.account_deletion_gate" not in migration


def test_0066_recovery_is_reviewer_approved_audited_and_bounded():
    migration = (
        ROOT / "alembic/versions/0066_terminal_cleanup_recovery.py"
    ).read_text(encoding="utf-8")

    assert 'revision = "0066_terminal_cleanup_recovery"' in migration
    assert 'down_revision = "0065_protect_maintainer_storage_queue"' in migration
    assert "MAX_RECOVERY_ATTEMPTS = 3" in migration
    assert "def _table_owner_for_ddl(" in migration
    assert "temporary SET ROLE membership for table owner" in migration
    assert migration.count("session_user<>'{MIGRATOR}'") == 2
    assert "cleanup_recovery_approvals" in migration
    assert "cleanup_recovery_events" in migration
    assert "account_deletion_recovery_approvals" in migration
    assert "account_deletion_recovery_events" in migration
    assert "GRANT EXECUTE ON FUNCTION" in migration
    assert "FROM {APP_RUNTIME},{STORAGE_WORKER},{STORAGE_EXECUTOR},{B2_WORKER}" in migration
    assert "FROM {APP_RUNTIME},{B2_WORKER}" in migration
    assert "GRANT USAGE ON SCHEMA vervfy_storage TO {MIGRATOR}" in migration
    assert "GRANT USAGE ON SCHEMA vervfy_b2 TO {MIGRATOR}" in migration
    assert "def _require_reviewer_function(" in migration
    assert "attempt_limit BETWEEN 1 AND 3" in migration
    assert "recovery_attempts BETWEEN 0 AND {MAX_RECOVERY_ATTEMPTS}" in migration
    assert "UPDATE vervfy_storage.cleanup_gate" not in migration
    assert "UPDATE vervfy_b2.account_deletion_gate" not in migration


def test_0066_supabase_recovery_rechecks_managed_identity_and_references():
    migration = (
        ROOT / "alembic/versions/0066_terminal_cleanup_recovery.py"
    ).read_text(encoding="utf-8")
    approval = migration.split(
        "CREATE FUNCTION vervfy_storage.approve_cleanup_recovery(", 1
    )[1].split("REVOKE ALL ON FUNCTION", 1)[0]
    claim = migration.split(
        "CREATE OR REPLACE FUNCTION vervfy_storage.claim_next_cleanup()", 1
    )[1].split("CREATE OR REPLACE FUNCTION vervfy_storage.complete_cleanup(", 1)[0]

    assert "obj.classification IS DISTINCT FROM 'managed'" in approval
    assert "obj.tenant_id IS NULL" in approval
    assert "job.requested_by IS DISTINCT FROM obj.tenant_id" in approval
    assert "obj.tenant_id IN ('{PROTECTED_OWNER}','{OWNER_A}')" in approval
    assert "obj.kind='legacy'" in approval
    assert "vervfy_storage._has_references(obj.path)" in approval
    assert "vervfy_storage._has_references(obj.path)" in claim
    assert "job.recovery_attempts>={MAX_RECOVERY_ATTEMPTS}" in claim
    assert "approval.attempts_used>=approval.attempt_limit" in claim
    assert "IF session_user<>'{STORAGE_WORKER}' THEN" in claim
    assert "IF NOT vervfy_storage.cleanup_gate_is_open() THEN RETURN; END IF" in claim
    assert "attempt_claimed" in claim
    assert "status='completed'" in migration


def test_0066_b2_recovery_pins_exact_version_and_keeps_completion_verified():
    migration = (
        ROOT / "alembic/versions/0066_terminal_cleanup_recovery.py"
    ).read_text(encoding="utf-8")
    approval = migration.split(
        "CREATE OR REPLACE FUNCTION vervfy_b2.approve_account_deletion_recovery(",
        1,
    )[1].split("for signature in", 1)[0]
    claim = migration.split(
        "CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items(", 1
    )[1].split(
        "CREATE OR REPLACE FUNCTION vervfy_b2.retry_account_deletion_item(", 1
    )[0]
    completion = migration.split(
        "CREATE OR REPLACE FUNCTION vervfy_b2.mark_account_deletion_done(", 1
    )[1].split(
        "CREATE OR REPLACE FUNCTION vervfy_b2.approve_account_deletion_recovery(",
        1,
    )[0]
    compact_claim = "".join(claim.split())
    compact_completion = "".join(completion.split())

    assert "vervfy_storage._b2_recovery_identity_matches(" in approval
    assert "vervfy_storage._b2_recovery_identity_matches(" in compact_claim
    assert "CREATE FUNCTION vervfy_storage._b2_recovery_identity_matches(" in migration
    assert "i.recovery_attempts<{MAX_RECOVERY_ATTEMPTS}" in compact_claim
    assert "a.attempts_used<a.attempt_limit" in compact_claim
    assert "owner_id IN ('{PROTECTED_OWNER}','{OWNER_A}')" in approval
    assert "ANDstatus='verifying'ANDsource_state='ready'" in compact_completion
    assert "verified_absent_at=pg_catalog.clock_timestamp()" in completion
    assert "DROP FUNCTION vervfy_b2.requeue_account_deletion_item(uuid,uuid)" in migration
    assert "old B2 replay function remains available" in migration


def test_0067_audits_holds_preserves_failures_and_guards_supabase_claims():
    migration = (
        ROOT / "alembic/versions/0067_auditable_account_cleanup_holds.py"
    ).read_text(encoding="utf-8")
    runner = (ROOT / "scripts/production_migration.py").read_text(
        encoding="utf-8"
    )

    assert 'revision = "0067_auditable_account_cleanup_holds"' in migration
    assert 'down_revision = "0066_terminal_cleanup_recovery"' in migration
    assert all(
        reason in migration
        for reason in (
            "legacy_object",
            "object_reserved",
            "object_uploading",
            "object_on_hold",
            "source_object_not_ready",
            "unrecorded_hold_reason",
        )
    )
    assert "SET error_code='unrecorded_hold_reason'" in migration
    assert "SET failure_code='unrecorded_hold_reason'" in migration
    assert "failure_code=COALESCE(failure_code,'manual_review')" in migration
    assert "failure_code=p_failure_code" in migration
    assert "protected_object.tenant_id NOT IN" in migration
    assert "AND tenant_id NOT IN" in migration
    assert '"vervfy_storage._queue(uuid,text)"' in migration
    assert "REVOKE CREATE" not in migration
    assert "UPDATE vervfy_storage.cleanup_gate" not in migration
    assert "UPDATE vervfy_b2.account_deletion_gate" not in migration
    assert "ACCOUNT_DELETION_AUDIT_TARGET_REVISION" in runner
    assert (
        "ACCOUNT_DELETION_AUDIT_TARGET_REVISION: 67" in runner
    )
