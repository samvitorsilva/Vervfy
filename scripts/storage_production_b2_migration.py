"""Guarded, forward-only production upgrade from storage revision 0039 to 0040."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

from alembic.config import Config
from sqlalchemy import text

from alembic import command

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
core = importlib.import_module("scripts.storage_production_migration")

B2_BASE_REVISION = "0034_storage_byte_reservations"
B2_START_REVISION = "0039_b2_artwork_mappings"
B2_TARGET_REVISION = "0040_atomic_artwork_tombstones"
B2_AUTHORIZATION = f"{B2_START_REVISION}..{B2_TARGET_REVISION}"
B2_MIGRATION_COUNT = 40
LIFECYCLE_OWNER = "vervfy_storage_lifecycle_owner"


class B2MigrationBlocked(core.MigrationBlocked):
    """A missing or mismatched B2 migration prerequisite."""


def validate_b2_migration_chain() -> None:
    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(AlembicConfig(str(core.ROOT / "alembic.ini")))
    chain = list(script.walk_revisions())
    heads = script.get_heads()
    # Later additive revisions may follow the B2 rollout target while this
    # runner still validates the exact 0039 -> 0040 rollout segment.
    later_revisions = (
        "0053_upload_job_worker",
        "0054_b2_track_lookup_requires_live_track",
        "0055_listening_duration",
        "0062_b2_deletion_all_accounts",
            "0061_b2_deletion_held_item_replay",
        "0060_b2_deletion_item_scoped_claims",
        "0059_b2_deletion_claim_scope",
        "0058_storage_cleanup_api_permissions",
        "0057_b2_account_deletion_outbox",
        "0056_managed_storage_cleanup_gate",
        "0052_upload_job_access",
        "0051_supabase_upload_recon",
        "0050_upload_retry_backoff",
        "0049_upload_queue_reconciliation",
        "0048_track_cover_cache_reader",
        "0047_recording_claim_guards",
        "0046_account_rls_remediation",
        "0045_recording_upload_recovery",
        "0044_b2_multi_account_inventory",
        "0043_read_track_artwork_holds",
        "0042_b2_transfer_budgets",
        "0041_user_storage_quota",
    )
    while (
        heads != [B2_TARGET_REVISION]
        and chain
        and chain[0].revision in later_revisions
    ):
        chain = chain[1:]
        heads = [chain[0].revision] if chain else []
    expected = (
        (B2_TARGET_REVISION, "0039_b2_artwork_mappings"),
        ("0039_b2_artwork_mappings", "0038_b2_direct_upload"),
        ("0038_b2_direct_upload", "0037_b2_track_runtime_api"),
        ("0037_b2_track_runtime_api", "0036_b2_disabled"),
        ("0036_b2_disabled", "0035_storage_providers"),
        ("0035_storage_providers", B2_BASE_REVISION),
    )
    if heads != [B2_TARGET_REVISION] or len(chain) != B2_MIGRATION_COUNT:
        raise B2MigrationBlocked("Local history must end at the reviewed 0040 revision")
    by_revision = {item.revision: item.down_revision for item in chain}
    if any(by_revision.get(revision) != parent for revision, parent in expected):
        raise B2MigrationBlocked("B2 migration revisions are not the approved linear chain")
    core.validate_migration_chain()


def load_b2_target(env=None):
    values = os.environ if env is None else env
    if values.get("VERVFY_PRODUCTION_START_REVISION") != B2_START_REVISION:
        raise B2MigrationBlocked(
            "VERVFY_PRODUCTION_START_REVISION must be exactly 0039_b2_artwork_mappings"
        )
    if values.get("VERVFY_B2_ENABLED", "0") != "0":
        raise B2MigrationBlocked("B2 must remain disabled during the migration")
    if values.get("VERVFY_B2_ACCOUNT_ALLOWLIST", "").strip():
        raise B2MigrationBlocked("B2 account allowlist must be empty during the migration")
    try:
        return core.load_target(
            values, allowed_start_revisions=(B2_START_REVISION,)
        )
    except core.MigrationBlocked as exc:
        raise B2MigrationBlocked(str(exc)) from None


def _target_preflight(connection, target) -> None:
    if target.start_revision != B2_START_REVISION:
        raise B2MigrationBlocked("B2 migration accepts only the exact 0039 source revision")
    try:
        core.preflight(
            connection,
            target,
            additional_start_revisions=(B2_START_REVISION,),
        )
    except core.MigrationBlocked as exc:
        raise B2MigrationBlocked(str(exc)) from None
    _verify_b2_start_state(connection)


def _verify_b2_start_state(connection) -> None:
    """Fail closed unless 0039 has the reviewed disabled B2 schema and grants."""
    with connection.begin():
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        connection.exec_driver_sql(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
        policy = connection.execute(text("""
            SELECT enabled,bucket,region,endpoint,storage_limit,tenant_limit,
                   daily_limit,monthly_limit,tenant_daily_limit,tenant_monthly_limit
            FROM vervfy_b2.policy WHERE id=1
        """)).one_or_none()
        expected_policy = (
            False, "vervfy-aiudio", "us-east-005",
            "https://s3.us-east-005.backblazeb2.com", 9_000_000_000,
            157_286_400, 250_000_000, 1_000_000_000, 100_000_000, 500_000_000,
        )
        if policy is None or tuple(policy) != expected_policy:
            raise B2MigrationBlocked("0039 B2 policy must match disabled safe defaults")
        connection.exec_driver_sql("RESET ROLE")

        tables = connection.execute(text("""
            SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='vervfy_b2' AND c.relkind='r'
            ORDER BY c.relname
        """)).all()
        if {row.relname for row in tables} != {"policy", "objects", "egress", "track_objects", "artwork_objects"} or any(
            not row.relrowsecurity or not row.relforcerowsecurity for row in tables
        ):
            raise B2MigrationBlocked("0039 B2 tables must all have enabled and forced RLS")

        direct_table_access = connection.execute(text("""
            SELECT c.relname
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='vervfy_b2' AND c.relkind IN ('r','p')
              AND (has_table_privilege('app_runtime',c.oid,'SELECT')
                OR has_table_privilege('app_runtime',c.oid,'INSERT')
                OR has_table_privilege('app_runtime',c.oid,'UPDATE')
                OR has_table_privilege('app_runtime',c.oid,'DELETE')
                OR has_table_privilege('app_runtime',c.oid,'TRUNCATE'))
        """)).all()
        if direct_table_access:
            raise B2MigrationBlocked("app_runtime must not have direct B2 table privileges")

        link_function = connection.execute(text(
            "SELECT pg_catalog.to_regprocedure('vervfy_b2.link_ready_track(text,uuid)')"
        )).scalar_one()
        if link_function is None:
            raise B2MigrationBlocked("0039 must contain link_ready_track")
        _verify_b2_quota_triggers(connection, include_artwork=True)


def _verify_b2_quota_triggers(connection, *, include_artwork: bool = False) -> None:
    required_triggers = {
        ("vervfy_b2", "objects", "b2_retained_table"),
        ("vervfy_b2", "egress", "b2_retained_table"),
        ("vervfy_b2", "objects", "b2_retained_rows"),
        ("vervfy_b2", "egress", "b2_retained_rows"),
        ("vervfy_b2", "track_objects", "b2_track_link_immutable"),
        ("vervfy_b2", "track_objects", "b2_track_link_no_truncate"),
        ("vervfy_b2", "objects", "combined_b2_quota"),
        ("vervfy_storage", "objects", "combined_storage_quota"),
    }
    if include_artwork:
        required_triggers.update(
            {
                ("vervfy_b2", "artwork_objects", "b2_artwork_link_immutable"),
                ("vervfy_b2", "artwork_objects", "b2_artwork_link_no_truncate"),
            }
        )
    triggers = connection.execute(text("""
        SELECT n.nspname,c.relname,t.tgname,t.tgenabled::text AS tgenabled
        FROM pg_catalog.pg_trigger t
        JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE NOT t.tgisinternal
          AND (t.tgname IN ('b2_retained_rows','b2_retained_table','b2_track_link_immutable',
                            'b2_track_link_no_truncate','b2_artwork_link_immutable',
                            'b2_artwork_link_no_truncate','combined_b2_quota',
                            'combined_storage_quota'))
    """)).all()
    enabled = {
        (row.nspname, row.relname, row.tgname)
        for row in triggers
        if row.tgenabled == "O"
    }
    if not required_triggers <= enabled:
        raise B2MigrationBlocked("Required quota or retention triggers are missing or disabled")


def _snapshot_existing_storage(connection):
    """Digest existing lifecycle rows without retaining their contents in memory."""
    connection.exec_driver_sql(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    result = {}
    for table, key in (
        ("namespaces", "id"),
        ("objects", "id"),
        ("cleanup_jobs", "object_id"),
    ):
        digest = hashlib.sha256()
        count = 0
        rows = connection.execute(
            text(
                f"SELECT (to_jsonb(row_data) - 'provider_id')::text "
                f"FROM vervfy_storage.{table} AS row_data ORDER BY {key}"
            )
        )
        for (serialized,) in rows:
            digest.update(serialized.encode("utf-8"))
            digest.update(b"\n")
            count += 1
        result[table] = (count, digest.hexdigest())
    result["shared_quota"] = tuple(
        connection.execute(
            text("SELECT tenant_limit_bytes,total_limit_bytes "
                 "FROM vervfy_storage.quota_policy WHERE id=1")
        ).one()
    )
    result["rls"] = tuple(
        connection.execute(text("""
            SELECT n.nspname,c.relname,c.relrowsecurity,c.relforcerowsecurity,
                   p.policyname,p.roles::text,p.cmd,p.qual,p.with_check
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_catalog.pg_policies p
              ON p.schemaname=n.nspname AND p.tablename=c.relname
            WHERE n.nspname IN ('public','vervfy_storage')
              AND c.relname<>'provider_quota_policy'
              AND (c.relrowsecurity OR c.relforcerowsecurity)
            ORDER BY n.nspname,c.relname,p.policyname
        """)).all()
    )
    connection.exec_driver_sql("RESET ROLE")
    return result


def _assert_writers_paused(connection) -> None:
    active = connection.execute(
        text("""
            SELECT count(*)
            FROM pg_catalog.pg_stat_activity
            WHERE datname=current_database()
              AND pid<>pg_backend_pid()
              AND usename IN ('app_runtime','storage_cleanup_worker')
              AND state<>'idle' AND xact_start IS NOT NULL
        """)
    ).scalar_one()
    if active:
        raise B2MigrationBlocked("Active storage writer or cleanup transactions remain")
    connection.exec_driver_sql(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    claimed = connection.execute(
        text("SELECT count(*) FROM vervfy_storage.cleanup_jobs WHERE state='claimed'")
    ).scalar_one()
    connection.exec_driver_sql("RESET ROLE")
    if claimed:
        raise B2MigrationBlocked("Storage cleanup claims must be drained before migration")


def _verify_b2_postflight(connection, before) -> None:
    core._verify_followup_result(
        connection, installation=False, expected_revision=B2_TARGET_REVISION
    )
    after = _snapshot_existing_storage(connection)
    if after != before:
        raise B2MigrationBlocked("Existing storage rows or shared quota values changed")
    # FORCE RLS also applies to the migration table owner. Read through the
    # reviewed lifecycle capability, as for the shared quota snapshot above.
    connection.exec_driver_sql(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    try:
        provider_quota = connection.execute(text("""
            SELECT provider_id,limit_bytes
            FROM vervfy_storage.provider_quota_policy
            ORDER BY provider_id
        """)).all()
    finally:
        connection.exec_driver_sql("RESET ROLE")
    if [tuple(row) for row in provider_quota] != [
        ("supabase", before["shared_quota"][1])
    ]:
        raise B2MigrationBlocked("Existing Supabase provider quota was not preserved")

    connection.exec_driver_sql(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    policy = connection.execute(text("""
        SELECT enabled,bucket,region,endpoint,storage_limit,tenant_limit,
               daily_limit,monthly_limit,tenant_daily_limit,tenant_monthly_limit
        FROM vervfy_b2.policy WHERE id=1
    """)).one_or_none()
    expected_policy = (
        False, "vervfy-aiudio", "us-east-005",
        "https://s3.us-east-005.backblazeb2.com", 9_000_000_000,
        157_286_400, 250_000_000, 1_000_000_000, 100_000_000, 500_000_000,
    )
    if policy is None or tuple(policy) != expected_policy:
        raise B2MigrationBlocked("B2 policy is missing, enabled, or differs from safe defaults")
    connection.exec_driver_sql("RESET ROLE")

    tables = connection.execute(text("""
        SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='vervfy_b2' AND c.relkind='r'
        ORDER BY c.relname
    """)).all()
    if {row.relname for row in tables} != {
        "policy", "objects", "egress", "track_objects", "artwork_objects"
    } or any(
        not row.relrowsecurity or not row.relforcerowsecurity for row in tables
    ):
        raise B2MigrationBlocked("0039 B2 tables must all have enabled and forced RLS")

    artwork_table = connection.execute(text("""
        SELECT pg_catalog.pg_get_userbyid(c.relowner),p.policyname,p.roles::text,
               p.cmd,p.qual,p.with_check
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_catalog.pg_policies p
          ON p.schemaname=n.nspname AND p.tablename=c.relname
        WHERE n.nspname='vervfy_b2' AND c.relname='artwork_objects'
    """)).all()
    if not artwork_table or any(row[0] != connection.exec_driver_sql("SELECT session_user").scalar_one() for row in artwork_table):
        raise B2MigrationBlocked("0039 artwork mapping ownership differs from the migration owner")
    if not any(
        row[1] == "b2_artwork_owner" and LIFECYCLE_OWNER in (row[2] or "")
        and row[3] == "ALL" and row[4] == "true" and row[5] == "true"
        for row in artwork_table
    ):
        raise B2MigrationBlocked("0039 artwork mapping RLS policy is missing or differs")
    artwork_column_acl = connection.execute(text("""
        SELECT
            has_table_privilege(:owner,'vervfy_b2.artwork_objects','SELECT'),
            has_table_privilege(:owner,'vervfy_b2.artwork_objects','INSERT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','owner','SELECT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','owner','INSERT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','track_id','SELECT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','track_id','INSERT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','object_id','SELECT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','object_id','INSERT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','linked_at','SELECT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','linked_at','INSERT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','revision','SELECT'),
            has_column_privilege(:owner,'vervfy_b2.artwork_objects','revision','INSERT')
    """), {"owner": LIFECYCLE_OWNER}).one()
    if tuple(artwork_column_acl) != (
        False, False, True, True, True, True, True, True, False, False, True, False
    ):
        raise B2MigrationBlocked("0039 artwork mapping column privileges differ")

    image_types = connection.execute(text("""
        SELECT pg_catalog.pg_get_constraintdef(c.oid)
        FROM pg_catalog.pg_constraint c
        WHERE c.conrelid='vervfy_b2.objects'::regclass
          AND c.conname='b2_object_content_type'
    """)).scalar_one_or_none()
    if image_types is None or any(mime not in image_types for mime in (
        "image/jpeg", "image/png", "image/webp", "image/avif"
    )):
        raise B2MigrationBlocked("0039 B2 image content types are missing")

    direct_table_access = connection.execute(text("""
        SELECT c.relname
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='vervfy_b2' AND c.relkind IN ('r','p')
          AND (has_table_privilege('app_runtime',c.oid,'SELECT')
            OR has_table_privilege('app_runtime',c.oid,'INSERT')
            OR has_table_privilege('app_runtime',c.oid,'UPDATE')
            OR has_table_privilege('app_runtime',c.oid,'DELETE')
            OR has_table_privilege('app_runtime',c.oid,'TRUNCATE'))
    """)).all()
    if direct_table_access:
        raise B2MigrationBlocked("app_runtime must not have direct B2 table privileges")

    procedures = connection.execute(text("""
        SELECT p.proname,pg_catalog.pg_get_function_identity_arguments(p.oid) AS args,
               has_function_privilege('app_runtime',p.oid,'EXECUTE') AS allowed
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2'
    """)).all()
    allowed = {
        ("reserve_object", "p_id uuid, p_size bigint, p_digest text, p_content_type text"),
        ("mark_object_ready", "p_id uuid, p_version text"),
        ("get_object", "p_id uuid"),
        ("inventory_match", "p_id uuid, p_size bigint, p_version text"),
        ("charge_egress", "p_bytes bigint"),
        ("reserve_track_object", "p_id uuid, p_track text, p_size bigint, p_digest text, p_content_type text"),
        ("get_track_object", "p_track text"),
        ("link_ready_track", "track text, obj uuid"),
        ("reserve_track_artwork", "p_id uuid, p_track text, p_size bigint, p_digest text, p_content_type text"),
        ("get_track_artwork", "p_track text"),
        ("reset_track_artwork", "p_track text"),
        ("reset_track_artwork_if_version", "p_track text, p_version uuid"),
    }
    granted = {(row.proname, row.args) for row in procedures if row.allowed}
    if granted != allowed:
        raise B2MigrationBlocked("B2 runtime procedure grants differ from the reviewed allowlist")

    artwork_function_acl = connection.execute(text("""
        SELECT p.proname,pg_catalog.pg_get_userbyid(p.proowner),
               has_function_privilege('app_runtime',p.oid,'EXECUTE'),
               has_function_privilege(current_user,p.oid,'EXECUTE'),
               has_function_privilege(:owner,p.oid,'EXECUTE'),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
                   ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
               ) AS public_execute
        FROM pg_catalog.pg_proc p
        WHERE p.oid IN (
            'vervfy_b2.reserve_track_artwork(uuid,text,bigint,text,text)'::regprocedure,
            'vervfy_b2.get_track_artwork(text)'::regprocedure,
            'vervfy_b2.reset_track_artwork(text)'::regprocedure,
            'vervfy_b2.guard_artwork_link()'::regprocedure,
            'vervfy_b2.reset_track_artwork_if_version(text,uuid)'::regprocedure
        )
        ORDER BY p.proname
    """), {"owner": LIFECYCLE_OWNER}).all()
    expected_artwork_function_acl = [
        ("get_track_artwork", LIFECYCLE_OWNER, True, False, True, False),
        ("guard_artwork_link", LIFECYCLE_OWNER, False, False, True, False),
        ("reserve_track_artwork", LIFECYCLE_OWNER, True, False, True, False),
        ("reset_track_artwork", LIFECYCLE_OWNER, True, False, True, False),
        ("reset_track_artwork_if_version", LIFECYCLE_OWNER, True, False, True, False),
    ]
    if [tuple(row) for row in artwork_function_acl] != expected_artwork_function_acl:
        raise B2MigrationBlocked("0039 artwork function ownership or EXECUTE ACL differs")

    connection.exec_driver_sql(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    provider_counts = connection.execute(text("""
        SELECT
          (SELECT count(*) FROM vervfy_storage.namespaces WHERE provider_id<>'supabase'),
          (SELECT count(*) FROM vervfy_storage.objects WHERE provider_id<>'supabase')
    """)).one()
    connection.exec_driver_sql("RESET ROLE")
    if tuple(provider_counts) != (0, 0):
        raise B2MigrationBlocked("Existing storage bindings must remain Supabase")

    _verify_b2_quota_triggers(connection, include_artwork=True)


def run_check(target) -> None:
    validate_b2_migration_chain()
    engine = core._engine(target)
    try:
        with engine.connect() as connection:
            _target_preflight(connection, target)
    finally:
        engine.dispose()


def run_upgrade(target, expires_at: str, *, writers_paused: bool) -> None:
    if not writers_paused:
        raise B2MigrationBlocked("Explicit storage-writers-paused confirmation is required")
    if os.environ.get("VERVFY_B2_ENABLED", "0") != "0" or os.environ.get(
        "VERVFY_B2_ACCOUNT_ALLOWLIST", ""
    ).strip():
        raise B2MigrationBlocked("B2 must remain disabled and have no account allowlist")
    validate_b2_migration_chain()
    core.validate_authorization(expires_at)
    engine = core._engine(target)
    try:
        with engine.connect() as connection:
            connection.execute(
                text("SELECT pg_catalog.pg_advisory_lock(:lock_id)"),
                {"lock_id": core.MIGRATION_LOCK_ID},
            )
            connection.commit()
            _target_preflight(connection, target)
            with connection.begin():
                _assert_writers_paused(connection)
                before = _snapshot_existing_storage(connection)
                core.validate_authorization(expires_at)
                config = Config(str(core.ROOT / "alembic.ini"))
                config.attributes["vervfy_production_migration_runner"] = True
                config.attributes["connection"] = connection
                with patch.dict(
                    os.environ,
                    {"DATABASE_URL": target.url.render_as_string(hide_password=False)},
                ):
                    command.upgrade(config, B2_TARGET_REVISION)
                _verify_b2_postflight(connection, before)
            connection.execute(
                text("SELECT pg_catalog.pg_advisory_unlock(:lock_id)"),
                {"lock_id": core.MIGRATION_LOCK_ID},
            )
            connection.commit()
    finally:
        engine.dispose()


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    check = subparsers.add_parser("check")
    check.add_argument("--confirm-project-ref", required=True)
    upgrade = subparsers.add_parser("upgrade")
    upgrade.add_argument("--confirm-project-ref", required=True)
    upgrade.add_argument("--authorize-production-migration", required=True,
                         choices=(B2_AUTHORIZATION,))
    upgrade.add_argument("--authorization-expires-at", required=True)
    upgrade.add_argument("--confirm-storage-writers-paused", action="store_true")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        target = load_b2_target()
        if args.confirm_project_ref != target.project_ref:
            raise B2MigrationBlocked("Confirmation does not match approved production project")
        validate_b2_migration_chain()
        if args.operation == "check":
            run_check(target)
            print("Read-only production B2 preflight passed at revision 0039")
        else:
            if args.authorize_production_migration != B2_AUTHORIZATION:
                raise B2MigrationBlocked("Migration authorization boundary mismatch")
            run_upgrade(
                target,
                args.authorization_expires_at,
                writers_paused=args.confirm_storage_writers_paused,
            )
            print("Production B2 migration completed at revision 0040; policy remains disabled")
        return 0
    except core.MigrationBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - details may contain connection data
        print(
            f"FAILED: production B2 migration stopped; error_type={type(exc).__name__}; "
            "details omitted",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
