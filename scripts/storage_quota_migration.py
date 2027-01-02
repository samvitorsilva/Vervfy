"""Guarded 0040 to 0041 upgrade. Importing this module performs no I/O."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from alembic import command

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import storage_production_migration as core

START = "0040_atomic_artwork_tombstones"
TARGET = "0041_user_storage_quota"
AUTHORIZATION = f"{START}..{TARGET}"
OWNER = "vervfy_storage_lifecycle_owner"
TENANT_TABLES = (
    "tracks",
    "favorites",
    "playlists",
    "track_listens",
    "provider_identities",
    "artist_photos",
    "upload_jobs",
    "auth_sessions",
)
PUBLIC_TABLES = ("users", "playlist_tracks", *TENANT_TABLES)
STORAGE_TABLES = ("namespaces", "objects", "cleanup_jobs")
B2_TABLES = ("objects", "egress", "track_objects", "artwork_objects")


def validate_chain():
    script = ScriptDirectory.from_config(Config(str(core.ROOT / "alembic.ini")))
    chain = list(script.walk_revisions())
    heads = script.get_heads()
    later_revisions = {
        "0062_b2_deletion_all_accounts",
            "0061_b2_deletion_held_item_replay",
        "0060_b2_deletion_item_scoped_claims",
        "0059_b2_deletion_claim_scope",
        "0053_upload_job_worker",
        "0054_b2_track_lookup_requires_live_track",
        "0055_listening_duration",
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
        "0042_b2_transfer_budgets",
        "0043_read_track_artwork_holds",
        "0044_b2_multi_account_inventory",
        "0045_recording_upload_recovery",
    }
    while heads != [TARGET] and chain and chain[0].revision in later_revisions:
        chain.pop(0)
        heads = [chain[0].revision] if chain else []
    if heads != [TARGET] or script.get_revision(TARGET).down_revision != START:
        raise core.MigrationBlocked("Expected exact 0040 to 0041 migration boundary")
    core.validate_migration_chain()


def snapshot(connection):
    """Fingerprint complete rows, including credentials and historical timestamps.

    Caller holds SHARE locks. No row values are returned or logged. Tenant reads
    use the existing policies; privileged storage reads use the lifecycle role.
    """
    result = {}
    actors = (
        connection.exec_driver_sql("SELECT id FROM public.users ORDER BY id")
        .scalars()
        .all()
    )

    def digest(name, query, parameters=None):
        count, checksum = 0, hashlib.sha256()
        for row in connection.execute(text(query), parameters or {}):
            checksum.update(row[0].encode())
            checksum.update(b"\n")
            count += 1
        result[name] = (count, checksum.hexdigest())

    digest(
        "users",
        "SELECT to_jsonb(t)::text FROM public.users t ORDER BY to_jsonb(t)::text",
    )
    for actor in actors:
        connection.execute(
            text("SELECT set_config('app.current_user_id',:actor,true)"),
            {"actor": actor},
        )
        for table in TENANT_TABLES:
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
        digest(
            "storage." + table,
            f"SELECT to_jsonb(t)::text FROM vervfy_storage.{table} t ORDER BY to_jsonb(t)::text",
        )
    connection.exec_driver_sql("RESET ROLE")
    for table in B2_TABLES:
        digest(
            "b2." + table,
            f"SELECT to_jsonb(t)::text FROM vervfy_b2.{table} t ORDER BY to_jsonb(t)::text",
        )
    return result


def policies(connection):
    connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
    shared = tuple(
        connection.exec_driver_sql(
            "SELECT tenant_limit_bytes,total_limit_bytes FROM vervfy_storage.quota_policy WHERE id=1"
        ).one()
    )
    b2 = dict(
        connection.exec_driver_sql("SELECT * FROM vervfy_b2.policy WHERE id=1")
        .mappings()
        .one()
    )
    connection.exec_driver_sql("RESET ROLE")
    return shared, b2


def apply_upgrade(connection):
    """Single caller-owned transaction; any failed invariant rolls it all back."""
    connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
    connection.exec_driver_sql("SET LOCAL statement_timeout='120s'")
    connection.exec_driver_sql("SET LOCAL search_path TO public")
    tables = [
        "public.alembic_version",
        *["public." + t for t in PUBLIC_TABLES],
        *["vervfy_storage." + t for t in (*STORAGE_TABLES, "quota_policy")],
        *["vervfy_b2." + t for t in (*B2_TABLES, "policy")],
    ]
    # Locks out account deletion, listen inserts and allocations until postflight.
    connection.exec_driver_sql("LOCK TABLE " + ",".join(tables) + " IN SHARE MODE")
    if connection.exec_driver_sql(
        "SELECT version_num FROM alembic_version"
    ).scalars().all() != [START]:
        raise core.MigrationBlocked("Upgrade requires exact revision 0040")
    if (
        connection.exec_driver_sql(
            "SELECT to_regclass('vervfy_storage.recording_claims')"
        ).scalar_one()
        is not None
    ):
        raise core.MigrationBlocked("Recording claims already exist at 0040")
    before = snapshot(connection)
    shared, b2 = policies(connection)
    config = Config(str(core.ROOT / "alembic.ini"))
    config.attributes.update(
        connection=connection, vervfy_production_migration_runner=True
    )
    command.upgrade(config, TARGET)
    if snapshot(connection) != before:
        raise core.MigrationBlocked(
            "Existing account, listening, or storage data changed"
        )
    after_shared, after_b2 = policies(connection)
    expected_b2 = dict(b2, tenant_limit=max(b2["tenant_limit"], 1073741824))
    if (
        after_shared != (max(shared[0], 1073741824), shared[1])
        or after_b2 != expected_b2
    ):
        raise core.MigrationBlocked("Unexpected policy changes")
    if connection.exec_driver_sql(
        "SELECT version_num FROM alembic_version"
    ).scalars().all() != [TARGET]:
        raise core.MigrationBlocked("Unexpected final revision")
    connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
    if connection.exec_driver_sql(
        "SELECT count(*) FROM vervfy_storage.recording_claims"
    ).scalar_one():
        raise core.MigrationBlocked("New claim table must be empty")
    connection.exec_driver_sql("RESET ROLE")
    core._check_storage_acl_inventory(
        connection,
        owner=OWNER,
        executor="vervfy_storage_cleanup",
        worker="storage_cleanup_worker",
    )


def run(target, *, upgrade=False, expires_at=None, writers_stopped=False):
    validate_chain()
    if upgrade:
        if not writers_stopped or os.environ.get("VERVFY_STORAGE_WRITES_PAUSED") != "1":
            raise core.MigrationBlocked(
                "Pause writes and explicitly confirm all application workers stopped"
            )
        core.validate_authorization(expires_at or "")
    engine = core._engine(target)
    try:
        with engine.connect() as connection:
            core.preflight(connection, target, additional_start_revisions=(START,))
            if not upgrade:
                return
            with connection.begin():
                if not connection.execute(
                    text("SELECT pg_try_advisory_xact_lock(:id)"),
                    {"id": core.MIGRATION_LOCK_ID},
                ).scalar_one():
                    raise core.MigrationBlocked("Another migration holds the lock")
                active = connection.exec_driver_sql(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND usename IN ('app_runtime','storage_cleanup_worker')"
                ).scalar_one()
                if active:
                    raise core.MigrationBlocked(
                        "Application and cleanup connections must be drained"
                    )
                with patch.dict(
                    os.environ,
                    {"DATABASE_URL": target.url.render_as_string(hide_password=False)},
                ):
                    apply_upgrade(connection)
                core._verify_followup_result(
                    connection, installation=False, expected_revision=TARGET
                )
                core.validate_authorization(expires_at)
    finally:
        engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("check", "upgrade"))
    parser.add_argument("--confirm-project-ref", required=True)
    parser.add_argument("--authorize-production-migration", choices=(AUTHORIZATION,))
    parser.add_argument("--authorization-expires-at")
    parser.add_argument("--confirm-all-writers-stopped", action="store_true")
    args = parser.parse_args(argv)
    try:
        target = core.load_target(allowed_start_revisions=(START,))
        if args.confirm_project_ref != target.project_ref:
            raise core.MigrationBlocked("Project confirmation differs")
        if (
            args.operation == "upgrade"
            and args.authorize_production_migration != AUTHORIZATION
        ):
            raise core.MigrationBlocked("Explicit migration authorization required")
        run(
            target,
            upgrade=args.operation == "upgrade",
            expires_at=args.authorization_expires_at,
            writers_stopped=args.confirm_all_writers_stopped,
        )
        print("Quota migration " + args.operation + " passed")
        return 0
    except core.MigrationBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - never expose credentials or row values
        print(f"FAILED: {type(exc).__name__}; details omitted", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
