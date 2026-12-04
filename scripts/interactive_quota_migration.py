"""Interactive launcher for the guarded 0040 to 0041 quota migration."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import sys
from pathlib import Path

from sqlalchemy.engine import URL

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import b2_held_artwork_migration as held_artwork_runner
from scripts import b2_multi_account_inventory_migration as inventory_runner
from scripts import b2_transfer_migration as transfer_runner
from scripts import storage_quota_migration as runner

ROOT = Path(__file__).resolve().parents[1]
class LauncherBlocked(RuntimeError):
    """A safe operator-facing stop reason."""


def _ask(prompt: str) -> str:
    value = input(prompt).strip()
    if not value:
        raise LauncherBlocked("A required response was empty")
    return value


def _environment(selected_runner=runner) -> tuple[dict[str, str], str]:
    mode = _ask("Connection mode (direct/session): ").lower()
    if mode not in ("direct", "session"):
        raise LauncherBlocked("Connection mode must be direct or session")
    ca_file = Path(_ask("Verified production CA bundle path: ")).expanduser().resolve(strict=True)
    if not ca_file.is_file() or not os.access(ca_file, os.R_OK):
        raise LauncherBlocked("CA path must name a readable file")
    password = getpass.getpass("Migration password (hidden): ")
    if not password:
        raise LauncherBlocked("Migration password cannot be empty")
    host = (f"db.{runner.core.PRODUCTION_PROJECT_REF}.supabase.co" if mode == "direct"
            else runner.core.SESSION_POOLER_HOST)
    username = (runner.core.PRODUCTION_MIGRATION_ROLE if mode == "direct" else
                f"{runner.core.PRODUCTION_MIGRATION_ROLE}.{runner.core.PRODUCTION_PROJECT_REF}")
    url = URL.create(
        "postgresql+psycopg", username=username, password=password,
        host=host, port=5432, database="postgres",
        query={"sslmode": "verify-full", "sslrootcert": str(ca_file)},
    ).render_as_string(hide_password=False)
    del password
    env = os.environ.copy()
    for name in ("DATABASE_URL", "MIGRATION_DATABASE_URL", *runner.core.FORBIDDEN_PG_ENV):
        env.pop(name, None)
    env.update(
        VERVFY_ENVIRONMENT="production",  # runner's explicit guarded mode
        VERVFY_PRODUCTION_PROJECT_REF=runner.core.PRODUCTION_PROJECT_REF,
        VERVFY_PRODUCTION_EXPECTED_DATABASE="postgres",
        VERVFY_PRODUCTION_EXPECTED_USER=runner.core.PRODUCTION_MIGRATION_ROLE,
        VERVFY_PRODUCTION_CONNECTION_MODE=mode,
        VERVFY_PRODUCTION_START_REVISION=selected_runner.START,
        VERVFY_PRODUCTION_CA_FILE=str(ca_file),
        VERVFY_PRODUCTION_DATABASE_URL=url,
        VERVFY_STORAGE_WRITES_PAUSED="1",
    )
    return env, url


def _verify_backup(*, acknowledge_no_backup: bool = False) -> None:
    if acknowledge_no_backup:
        print(
            "RISK: No verified backup is available. A failed migration or later "
            "incident may cause permanent data loss."
        )
        if _ask(
            "Acknowledge this risk and proceed without a backup "
            "(type PROCEED-WITHOUT-BACKUP): "
        ) != "PROCEED-WITHOUT-BACKUP":
            raise LauncherBlocked("No-backup risk was not acknowledged")
        return
    path = Path(_ask("Verified backup artifact path: ")).expanduser().resolve(strict=True)
    expected = _ask("Expected SHA-256 (64 hex characters): ").lower()
    if not path.is_file() or len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise LauncherBlocked("Backup artifact or SHA-256 value is invalid")
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise LauncherBlocked("Backup artifact SHA-256 does not match")
    if _ask("Confirm this backup was restored successfully to an isolated database (type RESTORE-VERIFIED): ") != "RESTORE-VERIFIED":
        raise LauncherBlocked("Isolated backup restore was not confirmed")


def _verify_postflight(env: dict[str, str], database_url: str, selected_runner=runner) -> None:
    target = selected_runner.core.load_target(env, allowed_start_revisions=(selected_runner.START,))
    if target.url.render_as_string(hide_password=False) != database_url:
        raise LauncherBlocked("Validated target changed during the operation")
    engine = runner.core._engine(target)
    try:
        with engine.connect() as conn, conn.begin():
            revision = conn.exec_driver_sql(
                "SELECT version_num FROM public.alembic_version"
            ).scalar_one()
            if revision != selected_runner.TARGET:
                raise LauncherBlocked("Postflight revision differs from the selected migration")
            if selected_runner is transfer_runner:
                transfer_runner.verify_postflight(conn)
                return
            if selected_runner is held_artwork_runner:
                held_artwork_runner.verify_postflight(conn)
                return
            if selected_runner is inventory_runner:
                inventory_runner.verify_postflight(conn)
                return
            owner = runner.OWNER
            conn.exec_driver_sql(f"SET LOCAL ROLE {owner}")
            shared = conn.exec_driver_sql(
                "SELECT tenant_limit_bytes FROM vervfy_storage.quota_policy WHERE id=1"
            ).scalar_one()
            b2_tenant = conn.exec_driver_sql(
                "SELECT tenant_limit FROM vervfy_b2.policy WHERE id=1"
            ).scalar_one()
            claims = conn.exec_driver_sql(
                "SELECT count(*) FROM vervfy_storage.recording_claims"
            ).scalar_one()
            if shared < 1073741824 or b2_tenant < 1073741824 or claims != 0:
                raise LauncherBlocked("Postflight quota or empty-claims check failed")
            conn.exec_driver_sql("RESET ROLE")
            runner.core._verify_followup_result(
                conn, installation=False, expected_revision=runner.TARGET
            )
    finally:
        engine.dispose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upgrade", action="store_true", help="apply after all gates pass")
    parser.add_argument("--transfer-0042", action="store_true", help="prepare or apply the guarded 0041 to 0042 B2 bandwidth migration")
    parser.add_argument("--held-artwork-0043", action="store_true", help="prepare or apply the guarded 0042 to 0043 tenant-safe held-artwork API migration")
    parser.add_argument("--multi-account-inventory-0044", action="store_true", help="prepare or apply the guarded 0043 to 0044 account-safe inventory migration")
    parser.add_argument("--postflight", action="store_true", help="run read-only 0042 postflight checks")
    parser.add_argument(
        "--acknowledge-no-backup",
        action="store_true",
        help="allow the interactive no-backup risk acknowledgment instead of backup verification",
    )
    args = parser.parse_args(argv)
    selected_count = sum((
        args.transfer_0042,
        args.held_artwork_0043,
        args.multi_account_inventory_0044,
    ))
    if selected_count > 1:
        parser.error("Choose only one 0042/0043/0044 migration")
    if args.postflight and not (
        args.transfer_0042 or args.held_artwork_0043 or args.multi_account_inventory_0044
    ):
        parser.error("--postflight requires a selected 0042, 0043, or 0044 migration")
    if args.postflight and args.upgrade:
        parser.error("--postflight cannot be combined with --upgrade")
    if not sys.stdin.isatty():
        print("BLOCKED: launcher requires an interactive terminal", file=sys.stderr)
        return 1
    try:
        selected_runner = (
            inventory_runner if args.multi_account_inventory_0044
            else held_artwork_runner if args.held_artwork_0043
            else transfer_runner if args.transfer_0042
            else runner
        )
        env, database_url = _environment(selected_runner)
        if not args.postflight:
            _verify_backup(acknowledge_no_backup=args.acknowledge_no_backup)
        if _ask("Confirm API, upload, cleanup, scheduled, and ingestion writers are stopped (type WRITERS-STOPPED): ") != "WRITERS-STOPPED":
            raise LauncherBlocked("All writers must be confirmed stopped")
        phrase = (
            "LOCAL-0042-0043" if args.held_artwork_0043
            else "LOCAL-0043-0044" if args.multi_account_inventory_0044
            else "LOCAL-0041-0042" if args.transfer_0042
            else "LOCAL-0040-0041"
        )
        if _ask(f"Type {phrase} to continue: ") != phrase:
            raise LauncherBlocked("Operation cancelled")
        target = selected_runner.core.load_target(env, allowed_start_revisions=(selected_runner.START,))
        if target.url.render_as_string(hide_password=False) != database_url:
            raise LauncherBlocked("Validated target changed during the operation")
        selected_runner.validate_chain()
        if args.postflight:
            selected_runner.run(target, operation="postflight")
            print(f"{selected_runner.TARGET} read-only postflight passed.")
        elif args.upgrade:
            expiry = _ask("Fresh authorization expiry in UTC RFC3339 (YYYY-MM-DDTHH:MM:SSZ): ")
            if selected_runner in (transfer_runner, held_artwork_runner, inventory_runner):
                selected_runner.run(target, operation="upgrade", expires_at=expiry, writers_stopped=True)
                _verify_postflight(env, database_url, selected_runner)
            else:
                selected_runner.run(target, upgrade=True, expires_at=expiry, writers_stopped=True)
                _verify_postflight(env, database_url)
            print(f"{selected_runner.TARGET} upgrade and postflight passed. Keep all writers stopped until reviewed.")
        else:
            if selected_runner in (transfer_runner, held_artwork_runner, inventory_runner):
                selected_runner.run(target, operation="check")
            else:
                selected_runner.run(target)
            print(f"{selected_runner.START} preflight passed. No migration was applied; rerun with --upgrade when authorized.")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nStopped; no further migration step was started.", file=sys.stderr)
        return 130
    except (LauncherBlocked, runner.core.MigrationBlocked, transfer_runner.core.MigrationBlocked) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - avoid leaking secrets or connection details
        print(f"FAILED: {type(exc).__name__}; details omitted", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
