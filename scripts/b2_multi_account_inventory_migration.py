"""Guarded, forward-only 0043 to 0044 B2 inventory-validation migration."""

from __future__ import annotations

import os
import sys
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from alembic import command

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import b2_transfer_migration as transfer
from scripts import storage_production_migration as core

START = "0043_read_track_artwork_holds"
TARGET = "0044_b2_multi_account_inventory"
AUTHORIZATION = f"{START}..{TARGET}"
OWNER = "vervfy_storage_lifecycle_owner"
FUNCTION = "vervfy_b2.inventory_matches(uuid[],bigint[],text[])"


def validate_chain():
    script = ScriptDirectory.from_config(Config(str(core.ROOT / "alembic.ini")))
    chain = list(script.walk_revisions())
    later_revisions = {
        "0062_b2_deletion_all_accounts",
            "0061_b2_deletion_held_item_replay",
        "0060_b2_deletion_item_scoped_claims",
        "0059_b2_deletion_claim_scope",
        "0058_storage_cleanup_api_permissions",
        "0057_b2_account_deletion_outbox",
        "0056_managed_storage_cleanup_gate",
        "0055_listening_duration",
        "0054_b2_track_lookup_requires_live_track",
        "0053_upload_job_worker",
        "0052_upload_job_access",
        "0051_supabase_upload_recon",
        "0050_upload_retry_backoff",
        "0049_upload_queue_reconciliation",
        "0048_track_cover_cache_reader",
        "0047_recording_claim_guards",
        "0046_account_rls_remediation",
        "0045_recording_upload_recovery",
    }
    while chain and chain[0].revision in later_revisions:
        chain = chain[1:]
    if len(chain) != 44 or chain[0].revision != TARGET:
        raise core.MigrationBlocked("Local history must end at reviewed 0044")
    if chain[0].down_revision != START or any(
        newer.down_revision != older.revision
        for newer, older in pairwise(chain)
    ):
        raise core.MigrationBlocked("Local migration history is not the approved linear chain")


def verify_start(connection):
    revisions = connection.exec_driver_sql(
        "SELECT version_num FROM public.alembic_version"
    ).scalars().all()
    if revisions != [START]:
        raise core.MigrationBlocked("Preflight requires exact revision 0043")
    if connection.execute(
        text("SELECT pg_catalog.to_regprocedure(:function) IS NOT NULL"),
        {"function": FUNCTION},
    ).scalar_one():
        raise core.MigrationBlocked("Inventory-validation function already exists at 0043")


def verify_postflight(connection):
    revisions = connection.exec_driver_sql(
        "SELECT version_num FROM public.alembic_version"
    ).scalars().all()
    if revisions != [TARGET]:
        raise core.MigrationBlocked("Postflight revision differs from 0044")
    function = connection.execute(
        text("""
            SELECT p.provolatile,p.prosecdef,pg_catalog.pg_get_userbyid(p.proowner),
                   has_function_privilege('app_runtime',p.oid,'EXECUTE'),
                   EXISTS(
                     SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
                     ) acl WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   ),
                   EXISTS(
                     SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
                     ) acl WHERE acl.grantee NOT IN (0,p.proowner,
                       'app_runtime'::regrole::oid) AND acl.privilege_type='EXECUTE'
                   )
            FROM pg_catalog.pg_proc p
            WHERE p.oid=pg_catalog.to_regprocedure(:function)
        """),
        {"function": FUNCTION},
    ).one_or_none()
    if function is None or tuple(function) != ("s", True, OWNER, True, False, False):
        raise core.MigrationBlocked("Inventory API ownership or execute scope differs")

    direct_access = connection.execute(
        text("""
            SELECT count(*) FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='vervfy_b2' AND c.relkind IN ('r','p')
              AND (has_table_privilege('app_runtime',c.oid,'SELECT')
                OR has_table_privilege('app_runtime',c.oid,'INSERT')
                OR has_table_privilege('app_runtime',c.oid,'UPDATE')
                OR has_table_privilege('app_runtime',c.oid,'DELETE')
                OR has_table_privilege('app_runtime',c.oid,'TRUNCATE'))
        """)
    ).scalar_one()
    if direct_access:
        raise core.MigrationBlocked("app_runtime has direct B2 table access")
    core._verify_followup_result(
        connection, installation=False, expected_revision=TARGET
    )
    transfer.verify_postflight(connection, expected_revision=TARGET)


def apply_upgrade(connection):
    connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
    connection.exec_driver_sql("SET LOCAL statement_timeout='120s'")
    connection.exec_driver_sql("SET LOCAL search_path TO public")
    connection.exec_driver_sql(
        "LOCK TABLE public.alembic_version,vervfy_b2.objects,vervfy_b2.policy IN SHARE MODE"
    )
    verify_start(connection)
    before = transfer.snapshot(connection)
    config = Config(str(core.ROOT / "alembic.ini"))
    config.attributes.update(
        connection=connection, vervfy_production_migration_runner=True
    )
    command.upgrade(config, TARGET)
    if transfer.snapshot(connection) != before:
        raise core.MigrationBlocked("Migration changed retained rows")
    verify_postflight(connection)


def run(target, *, operation="check", expires_at=None, writers_stopped=False):
    validate_chain()
    if operation not in {"check", "upgrade", "postflight"}:
        raise core.MigrationBlocked("Unsupported operation")
    if operation == "upgrade":
        if not writers_stopped or os.environ.get("VERVFY_STORAGE_WRITES_PAUSED") != "1":
            raise core.MigrationBlocked("Pause writes and explicitly confirm all writers stopped")
        core.validate_authorization(expires_at or "")
    engine = core._engine(target)
    try:
        with engine.connect() as connection:
            if operation == "postflight":
                with connection.begin():
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    core._verify_client_tls(connection)
                    identity = connection.exec_driver_sql(
                        "SELECT current_database(),session_user,current_user,current_schema()"
                    ).one()
                    if tuple(identity) != (
                        target.database,
                        target.username,
                        target.username,
                        "public",
                    ):
                        raise core.MigrationBlocked("Postflight identity differs")
                    verify_postflight(connection)
                return
            core.preflight(connection, target, additional_start_revisions=(START,))
            if operation == "check":
                with connection.begin():
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    verify_start(connection)
                return
            with connection.begin():
                if not connection.execute(
                    text("SELECT pg_try_advisory_xact_lock(:id)"),
                    {"id": core.MIGRATION_LOCK_ID},
                ).scalar_one():
                    raise core.MigrationBlocked("Another migration holds the lock")
                active = connection.exec_driver_sql("""
                    SELECT count(*) FROM pg_stat_activity
                    WHERE datname=current_database() AND pid<>pg_backend_pid()
                      AND usename IN ('app_runtime','storage_cleanup_worker')
                """).scalar_one()
                if active:
                    raise core.MigrationBlocked("Application and cleanup connections must be drained")
                with patch.dict(
                    os.environ,
                    {"DATABASE_URL": target.url.render_as_string(hide_password=False)},
                ):
                    apply_upgrade(connection)
                core.validate_authorization(expires_at or "")
    finally:
        engine.dispose()


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("check", "upgrade", "postflight"))
    parser.add_argument("--confirm-project-ref", required=True)
    parser.add_argument("--authorize-production-migration", choices=(AUTHORIZATION,))
    parser.add_argument("--authorization-expires-at")
    parser.add_argument("--confirm-all-writers-stopped", action="store_true")
    args = parser.parse_args(argv)
    try:
        target = core.load_target(allowed_start_revisions=(START,))
        if target.project_ref != args.confirm_project_ref:
            raise core.MigrationBlocked("Project confirmation differs")
        if args.operation == "upgrade" and args.authorize_production_migration != AUTHORIZATION:
            raise core.MigrationBlocked("Explicit migration authorization required")
        run(
            target,
            operation=args.operation,
            expires_at=args.authorization_expires_at,
            writers_stopped=args.confirm_all_writers_stopped,
        )
        print(f"0044 {args.operation} passed")
        return 0
    except core.MigrationBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - avoid leaking connection details
        print(f"FAILED: {type(exc).__name__}; details omitted", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
