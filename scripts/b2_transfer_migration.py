"""Guarded, forward-only 0041 to 0042 B2 transfer-budget migration."""

from __future__ import annotations

import argparse
import hashlib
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
from scripts import storage_production_migration as core

START = "0041_user_storage_quota"
TARGET = "0042_b2_transfer_budgets"
AUTHORIZATION = f"{START}..{TARGET}"
OWNER = "vervfy_storage_lifecycle_owner"
PUBLIC_TABLES = (
    "users", "tracks", "favorites", "playlists", "playlist_tracks",
    "track_listens", "provider_identities", "artist_photos", "upload_jobs",
    "auth_sessions",
)
STORAGE_TABLES = (
    "namespaces", "objects", "cleanup_jobs", "quota_policy",
    "provider_quota_policy", "recording_claims",
)
B2_TABLES = ("objects", "egress", "track_objects", "artwork_objects")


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
        "0044_b2_multi_account_inventory",
        "0043_read_track_artwork_holds",
    }
    while chain and chain[0].revision in later_revisions:
        chain = chain[1:]
    heads = [chain[0].revision] if chain else []
    if heads != [TARGET] or len(chain) != 42:
        raise core.MigrationBlocked("Local history must end at reviewed 0042")
    by_revision = {revision.revision: revision.down_revision for revision in chain}
    if by_revision.get(TARGET) != START or any(
        newer.down_revision != older.revision
        for newer, older in pairwise(chain)
    ):
        raise core.MigrationBlocked("Local migration history is not the approved linear chain")


def snapshot(connection):
    """Digest full existing rows while omitting only the newly-added purpose field."""
    result = {}
    actors = connection.exec_driver_sql("SELECT id FROM public.users ORDER BY id").scalars().all()

    def digest(name, query, parameters=None):
        count, checksum = 0, hashlib.sha256()
        for (row,) in connection.execute(text(query), parameters or {}):
            checksum.update(row.encode("utf-8"))
            checksum.update(b"\n")
            count += 1
        result[name] = (count, checksum.hexdigest())

    digest("users", "SELECT to_jsonb(t)::text FROM public.users t ORDER BY to_jsonb(t)::text")
    for actor in actors:
        connection.execute(text("SELECT set_config('app.current_user_id',:actor,true)"), {"actor": actor})
        for table in ("tracks", "favorites", "playlists", "track_listens", "provider_identities", "artist_photos", "upload_jobs", "auth_sessions"):
            digest(
                (actor, table),
                f"SELECT to_jsonb(t)::text FROM public.{table} t WHERE user_id=:actor ORDER BY to_jsonb(t)::text",
                {"actor": actor},
            )
        digest(
            (actor, "playlist_tracks"),
            "SELECT to_jsonb(t)::text FROM public.playlist_tracks t JOIN public.playlists p ON p.id=t.playlist_id WHERE p.user_id=:actor ORDER BY to_jsonb(t)::text",
            {"actor": actor},
        )
    connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
    for table in STORAGE_TABLES:
        digest("storage." + table, f"SELECT to_jsonb(t)::text FROM vervfy_storage.{table} t ORDER BY to_jsonb(t)::text")
    connection.exec_driver_sql("RESET ROLE")
    connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
    for table in B2_TABLES:
        if table == "artwork_objects":
            digest(
                "b2." + table,
                "SELECT jsonb_build_array(owner,track_id,object_id,revision)::text "
                "FROM vervfy_b2.artwork_objects ORDER BY owner,track_id,revision",
            )
            continue
        expression = "(to_jsonb(t) - 'purpose')::text" if table == "egress" else "to_jsonb(t)::text"
        digest("b2." + table, f"SELECT {expression} FROM vervfy_b2.{table} t ORDER BY to_jsonb(t)::text")
    connection.exec_driver_sql("RESET ROLE")
    return result


def _policy(connection):
    connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
    row = connection.exec_driver_sql("SELECT * FROM vervfy_b2.policy WHERE id=1").mappings().one_or_none()
    connection.exec_driver_sql("RESET ROLE")
    return dict(row) if row else None


def verify_start(connection):
    if connection.exec_driver_sql(
        "SELECT version_num FROM public.alembic_version"
    ).scalars().all() != [START]:
        raise core.MigrationBlocked("Preflight requires exact revision 0041")
    policy = _policy(connection)
    expected = {
        "bucket": "vervfy-aiudio",
        "region": "us-east-005",
        "endpoint": "https://s3.us-east-005.backblazeb2.com",
        "storage_limit": 9_000_000_000,
        "tenant_limit": 1_073_741_824,
        "daily_limit": 250_000_000,
        "monthly_limit": 1_000_000_000,
        "tenant_daily_limit": 100_000_000,
        "tenant_monthly_limit": 500_000_000,
    }
    # Production may have been deliberately activated after the reviewed
    # defaults were installed. 0042 must preserve that gate, not reset it.
    if policy is None or not isinstance(policy.get("enabled"), bool) or any(
        policy.get(key) != value for key, value in expected.items()
    ):
        raise core.MigrationBlocked("0041 B2 policy differs from reviewed source defaults")
    purpose_column = connection.execute(text("""
        SELECT EXISTS(SELECT 1 FROM information_schema.columns
          WHERE table_schema='vervfy_b2' AND table_name='egress' AND column_name='purpose')
    """)).scalar_one()
    if purpose_column:
        raise core.MigrationBlocked("Source database already contains the 0042 purpose column")


def verify_postflight(connection, *, expected_revision=TARGET):
    revisions = connection.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalars().all()
    if revisions != [expected_revision]:
        raise core.MigrationBlocked("Postflight revision differs from 0042")
    policy = _policy(connection)
    expected = {
        "bucket": "vervfy-aiudio",
        "region": "us-east-005",
        "endpoint": "https://s3.us-east-005.backblazeb2.com",
        "storage_limit": 9_000_000_000,
        "tenant_limit": 1_073_741_824,
        "daily_limit": 3_000_000_000,
        "monthly_limit": 27_000_000_000,
        "tenant_daily_limit": 1_073_741_824,
        "tenant_monthly_limit": 1_073_741_824,
    }
    if policy is None or not isinstance(policy.get("enabled"), bool) or any(
        policy.get(key) != value for key, value in expected.items()
    ):
        raise core.MigrationBlocked("Postflight B2 policy differs")
    tables = connection.execute(text("""
        SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='vervfy_b2' AND c.relkind='r'
    """)).all()
    if {row.relname for row in tables} != {"policy", "objects", "egress", "track_objects", "artwork_objects"} or any(not row.relrowsecurity or not row.relforcerowsecurity for row in tables):
        raise core.MigrationBlocked("Postflight B2 RLS is not enabled and forced on every table")
    direct_privileges = connection.execute(text("""
        SELECT c.relname
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='vervfy_b2' AND c.relkind IN ('r','p')
          AND (has_table_privilege('app_runtime',c.oid,'SELECT')
            OR has_table_privilege('app_runtime',c.oid,'INSERT')
            OR has_table_privilege('app_runtime',c.oid,'UPDATE')
            OR has_table_privilege('app_runtime',c.oid,'DELETE')
            OR has_table_privilege('app_runtime',c.oid,'TRUNCATE'))
    """)).all()
    if direct_privileges:
        raise core.MigrationBlocked("Postflight app_runtime has direct B2 table privileges")
    function = connection.execute(text("""
        SELECT p.prosecdef,pg_catalog.pg_get_userbyid(p.proowner),
               has_function_privilege('app_runtime',p.oid,'EXECUTE')
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2' AND p.proname='charge_egress'
          AND pg_catalog.pg_get_function_identity_arguments(p.oid)='p_bytes bigint, p_purpose text'
    """)).one_or_none()
    if function is None or tuple(function) != (True, OWNER, True):
        raise core.MigrationBlocked("Postflight charge function ownership or access differs")
    old_entry = connection.execute(text("""
        SELECT has_function_privilege('app_runtime','vervfy_b2.charge_egress(bigint)','EXECUTE')
    """)).scalar_one()
    if old_entry:
        raise core.MigrationBlocked("Postflight legacy charge function remains executable")
    connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
    invalid = connection.execute(
        text(
            """
            SELECT count(*)
            FROM vervfy_b2.egress
            WHERE purpose IS NULL
               OR purpose NOT IN ('legacy','verification','playback')
            """
        )
    ).scalar_one()
    connection.exec_driver_sql("RESET ROLE")
    if invalid:
        raise core.MigrationBlocked("Existing transfer rows contain an invalid purpose")


def apply_upgrade(connection):
    connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
    connection.exec_driver_sql("SET LOCAL statement_timeout='120s'")
    connection.exec_driver_sql("SET LOCAL search_path TO public")
    tables = ["public.alembic_version", *["public." + name for name in PUBLIC_TABLES],
              *["vervfy_storage." + name for name in STORAGE_TABLES],
              *["vervfy_b2." + name for name in (*B2_TABLES, "policy")]]
    connection.exec_driver_sql("LOCK TABLE " + ",".join(tables) + " IN SHARE MODE")
    verify_start(connection)
    before = snapshot(connection)
    prior_policy = _policy(connection)
    config = Config(str(core.ROOT / "alembic.ini"))
    config.attributes.update(connection=connection, vervfy_production_migration_runner=True)
    command.upgrade(config, TARGET)
    if snapshot(connection) != before:
        raise core.MigrationBlocked("Account, listening, artwork, mapping, or retained storage rows changed")
    if _policy(connection) != dict(prior_policy, daily_limit=3_000_000_000, monthly_limit=27_000_000_000, tenant_daily_limit=1_073_741_824, tenant_monthly_limit=1_073_741_824):
        raise core.MigrationBlocked("Unexpected B2 policy changes")
    verify_postflight(connection)


def run(target, *, operation="check", expires_at=None, writers_stopped=False):
    validate_chain()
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
                        raise core.MigrationBlocked(
                            "Postflight database identity differs from the approved target"
                        )
                    verify_postflight(connection)
                return
            core.preflight(connection, target, additional_start_revisions=(START,))
            if operation != "upgrade":
                with connection.begin():
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    verify_start(connection)
                return
            with connection.begin():
                if not connection.execute(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": core.MIGRATION_LOCK_ID}).scalar_one():
                    raise core.MigrationBlocked("Another migration holds the lock")
                active = connection.exec_driver_sql("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND usename IN ('app_runtime','storage_cleanup_worker')").scalar_one()
                if active:
                    raise core.MigrationBlocked("Application and cleanup connections must be drained")
                with patch.dict(os.environ, {"DATABASE_URL": target.url.render_as_string(hide_password=False)}):
                    apply_upgrade(connection)
                core.validate_authorization(expires_at)
    finally:
        engine.dispose()


def main(argv=None):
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
        run(target, operation=args.operation, expires_at=args.authorization_expires_at,
            writers_stopped=args.confirm_all_writers_stopped)
        print(f"0042 {args.operation} passed")
        return 0
    except core.MigrationBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - avoid leaking credentials or row values
        print(f"FAILED: {type(exc).__name__}; details omitted", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
