"""Interactive, guarded launcher for the production 0039 to 0040 migration."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
import re
from datetime import UTC, datetime

import httpx
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sqlalchemy.engine import URL

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import storage_production_b2_migration as runner
from scripts import storage_production_migration as core

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_API_ORIGIN = "https://vervfy.onrender.com"
HEALTH_TIMEOUT_SECONDS = 12


class LauncherBlocked(RuntimeError):
    """Operator-facing message containing no credential or upstream error text."""


def _ask(prompt: str) -> str:
    value = input(prompt).strip()
    if not value:
        raise ValueError("A required response was empty")
    return value


def _environment() -> dict[str, str]:
    mode = _ask("Connection mode (direct/session): ").lower()
    if mode not in ("direct", "session"):
        raise ValueError("Connection mode must be direct or session")

    ca_file = Path(_ask("Verified production CA bundle path: ")).expanduser().resolve(strict=True)
    if not ca_file.is_file() or not os.access(ca_file, os.R_OK):
        raise ValueError("The CA path must name a readable file")

    password = getpass.getpass("Restricted production migration password: ")
    if not password:
        raise ValueError("Migration password cannot be empty")

    host = (
        f"db.{core.PRODUCTION_PROJECT_REF}.supabase.co"
        if mode == "direct"
        else core.SESSION_POOLER_HOST
    )
    username = (
        core.PRODUCTION_MIGRATION_ROLE
        if mode == "direct"
        else f"{core.PRODUCTION_MIGRATION_ROLE}.{core.PRODUCTION_PROJECT_REF}"
    )
    url = URL.create(
        "postgresql+psycopg",
        username=username,
        password=password,
        host=host,
        port=5432,
        database="postgres",
        query={"sslmode": "verify-full", "sslrootcert": str(ca_file)},
    ).render_as_string(hide_password=False)
    del password

    env = os.environ.copy()
    for name in (
        "DATABASE_URL", "MIGRATION_DATABASE_URL", "PGHOST", "PGPORT", "PGDATABASE",
        "PGUSER", "PGPASSWORD", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE",
        "PGSSLMODE", "PGSSLROOTCERT",
    ):
        env.pop(name, None)
    env.update(
        {
            "VERVFY_ENVIRONMENT": "production",
            "VERVFY_PRODUCTION_PROJECT_REF": core.PRODUCTION_PROJECT_REF,
            "VERVFY_PRODUCTION_EXPECTED_DATABASE": "postgres",
            "VERVFY_PRODUCTION_EXPECTED_USER": core.PRODUCTION_MIGRATION_ROLE,
            "VERVFY_PRODUCTION_CONNECTION_MODE": mode,
            "VERVFY_PRODUCTION_START_REVISION": runner.B2_START_REVISION,
            "VERVFY_PRODUCTION_CA_FILE": str(ca_file),
            "VERVFY_PRODUCTION_DATABASE_URL": url,
            "VERVFY_B2_ENABLED": "0",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "",
            "VERVFY_B2_ARTWORK_ENABLED": "0",
        }
    )
    return env


def _verify_service_health_and_writer_pause() -> None:
    """Require a healthy API and a live write-pause guard before DB preflight."""
    health_url = f"{PRODUCTION_API_ORIGIN}/healthz"
    try:
        with urlopen(
            Request(health_url, headers={"Cache-Control": "no-cache"}),
            timeout=HEALTH_TIMEOUT_SECONDS,
        ) as response:
            if response.status != 200 or response.read(128).strip() != b"ok":
                raise LauncherBlocked("Production API health check did not return 200 ok")
    except (OSError, URLError) as exc:
        raise LauncherBlocked("Production API health check failed") from exc

    # The route has a write-pause dependency before auth/CSRF and cannot mutate
    # without a valid user and CSRF token. A 503 with this exact detail proves
    # the deployed API has VERVFY_STORAGE_WRITES_PAUSED=1; any other result
    # stops this launcher before it contacts PostgreSQL.
    probe_url = f"{PRODUCTION_API_ORIGIN}/api/tracks/__writer_pause_probe__/cover"
    try:
        response = urlopen(
            Request(
                probe_url,
                method="DELETE",
            ),
            timeout=HEALTH_TIMEOUT_SECONDS,
        )
    except HTTPError as exc:
        body = exc.read(2048)
        try:
            detail = json.loads(body).get("detail")
        except (json.JSONDecodeError, AttributeError, TypeError):
            detail = None
        if exc.code == 503 and detail == "Storage changes are temporarily paused":
            return
        raise LauncherBlocked(
            "Production write-pause probe did not return the expected paused response"
        ) from None
    except (OSError, URLError) as exc:
        raise LauncherBlocked("Production write-pause probe failed") from exc
    else:
        response.close()
        raise LauncherBlocked(
            "Production writes are not confirmed paused; refusing database preflight"
        )


def _run_read_only_preflight(env: dict[str, str]) -> int:
    command = [
        sys.executable,
        str(ROOT / "scripts" / "storage_production_b2_migration.py"),
        "check",
        "--confirm-project-ref",
        core.PRODUCTION_PROJECT_REF,
    ]
    return subprocess.run(command, cwd=ROOT, env=env, check=False).returncode


SERVICE = "srv-dbbsh8bncjis73c032h0"
AUDIO = "VERVFY_B2_ENABLED"
ACCOUNTS = "VERVFY_B2_ACCOUNT_ALLOWLIST"
PAUSE = "VERVFY_STORAGE_WRITES_PAUSED"
ART = "VERVFY_B2_ARTWORK_ENABLED"


def rollout(env):
    if not sys.stdin.isatty():
        raise LauncherBlocked("Rollout requires an interactive terminal")
    token = getpass.getpass("Render API key: ")
    if not token:
        raise ValueError("Missing Render API key")

    def api(method, path, payload=None):
        response = httpx.request(
            method, "https://api.render.com/v1/services/" + SERVICE + path,
            headers={"Authorization": "Bearer " + token}, json=payload,
            timeout=30, follow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise LauncherBlocked(f"Render {method} {path} returned {response.status_code}")
        return response.json() if response.content else None

    def settings():
        return {key: api("GET", "/env-vars/" + key)["value"]
                for key in (AUDIO, ACCOUNTS, PAUSE, ART)}

    def live_commit():
        deploy = api("GET", "/deploys?limit=1")[0]["deploy"]
        if deploy["status"] != "live":
            raise LauncherBlocked("Latest Render deployment must be live")
        return deploy["commit"]["id"]

    def configure(before, after, *, force_deploy=False):
        if settings() != before or live_commit() != commit:
            raise LauncherBlocked("Render configuration or live release changed")
        for key, value in after.items():
            if value != before[key]:
                api("PUT", "/env-vars/" + key, {"value": value})
        if before != after or force_deploy:
            deploy_id = api("POST", "/deploys", {"commitId": commit})["id"]
            if not re.fullmatch(r"dep-[a-z0-9]+", deploy_id):
                raise LauncherBlocked("Unexpected Render deployment ID")
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                status = api("GET", "/deploys/" + deploy_id)["status"]
                if status == "live":
                    break
                if status not in {"created", "queued", "build_in_progress",
                                  "pre_deploy_in_progress", "update_in_progress"}:
                    raise LauncherBlocked("Render deployment did not succeed")
                time.sleep(5)
            else:
                raise LauncherBlocked("Render deployment timed out")
        if settings() != after or live_commit() != commit:
            raise LauncherBlocked("Render settings verification failed")
        _verify_service_health_and_writer_pause()

    target = runner.load_b2_target(env)
    runner.validate_b2_migration_chain()
    _verify_service_health_and_writer_pause()
    commit = live_commit()
    current = settings()
    state = Path.home() / ".vervfy-0040-recovery.json"
    if state.exists():
        try:
            saved = json.loads(state.read_text())
            original = saved["settings"]
            previous = saved["policy_enabled"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            raise LauncherBlocked("Recovery file is unreadable; preserve it for review") from None
        if (saved.get("service") != SERVICE or saved.get("commit") != commit
                or set(original) != {AUDIO, ACCOUNTS, PAUSE, ART}
                or original[PAUSE] != "1" or original[ART] != "0"
                or not isinstance(previous, bool)):
            raise LauncherBlocked("Recovery file does not match this service, release, or rollout")
        if (current[ACCOUNTS] != original[ACCOUNTS]
                or current[PAUSE] != "1" or current[ART] != "0"
                or current[AUDIO] not in {original[AUDIO], "0"}):
            raise LauncherBlocked("Current settings drift from the saved recovery state")
    else:
        original = current
        previous = None
        if original[PAUSE] != "1" or original[ART] != "0":
            raise LauncherBlocked("Require paused writers and disabled artwork")
    # Keep the account allowlist intact while B2 is disabled. In particular,
    # do not PUT an empty allowlist value: Render rejects that update.
    disabled = {**original, AUDIO: "0"}
    engine = core._engine(target)

    def policy(conn, revision, expected=None, change=None):
        if conn.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one() != revision:
            raise LauncherBlocked("Unexpected migration revision")
        conn.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
        row = conn.exec_driver_sql("""
            SELECT enabled, bucket, region, endpoint, storage_limit, tenant_limit,
                   daily_limit, monthly_limit, tenant_daily_limit, tenant_monthly_limit
            FROM vervfy_b2.policy WHERE id=1 FOR UPDATE
        """).one()
        if tuple(row[1:]) != ("vervfy-aiudio", "us-east-005",
                "https://s3.us-east-005.backblazeb2.com", 9000000000, 157286400,
                250000000, 1000000000, 100000000, 500000000):
            raise LauncherBlocked("Unexpected B2 location or quota limits")
        if expected is not None and row.enabled != expected:
            raise LauncherBlocked("B2 enable flag changed")
        if change is not None and row.enabled != change:
            value = conn.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=%s WHERE id=1 RETURNING enabled",
                (change,),
            ).scalar_one()
            if value != change:
                raise LauncherBlocked("B2 policy update failed")
        return row.enabled

    try:
        with engine.connect() as conn:
            core.preflight(conn, target, additional_start_revisions=(runner.B2_START_REVISION,))
        with engine.begin() as conn:
            live_policy = policy(conn, runner.B2_START_REVISION)
            if previous is not None and live_policy not in (previous, False):
                raise LauncherBlocked("Database policy drift from saved recovery state")
            if previous is None:
                previous = live_policy
        if _ask("Confirm workers drained, lock benchmark accepted and exclusive maintenance window. Type APPLY-0040: ") != "APPLY-0040":
            raise LauncherBlocked("Rollout cancelled")
        if not state.exists():
            with os.fdopen(os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                json.dump(dict(service=SERVICE, commit=commit, settings=original, policy_enabled=previous), file)
                file.flush()
                os.fsync(file.fileno())
            print(f"Saved recovery settings to {state}. On failure reconcile before restarting.")
        configure(current, disabled, force_deploy=state.exists() and current == disabled)
        with engine.begin() as conn:
            runner._assert_writers_paused(conn)
            policy(conn, runner.B2_START_REVISION, live_policy, False)
        if _run_read_only_preflight(env):
            raise LauncherBlocked("Read-only migration preflight failed")
        _verify_service_health_and_writer_pause()
        expiry = (datetime.now(UTC) + core.AUTHORIZATION_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = subprocess.run([
            sys.executable, str(ROOT / "scripts/storage_production_b2_migration.py"),
            "upgrade", "--confirm-project-ref", target.project_ref,
            "--authorize-production-migration", runner.B2_AUTHORIZATION,
            "--authorization-expires-at", expiry, "--confirm-storage-writers-paused",
        ], cwd=ROOT, env=env)
        if result.returncode:
            raise LauncherBlocked("Guarded upgrade or transactional postflight failed")
        configure(disabled, disabled)
        with engine.begin() as conn:
            policy(conn, runner.B2_TARGET_REVISION, False, False)
        state.unlink()
        print("0040 postflight passed; B2 remains disabled and writers remain paused for validation.")
    finally:
        engine.dispose()


def main(argv=()) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rollout", action="store_true")
    parser.add_argument(
        "--quota-0041",
        action="store_true",
        help="launch the guarded 0040 to 0041 quota migration",
    )
    parser.add_argument(
        "--quota-0042",
        action="store_true",
        help="launch the guarded 0041 to 0042 B2 transfer-budget migration",
    )
    parser.add_argument(
        "--held-artwork-0043",
        action="store_true",
        help="launch the guarded 0042 to 0043 tenant-safe held-artwork API migration",
    )
    parser.add_argument(
        "--multi-account-inventory-0044",
        action="store_true",
        help="launch the guarded 0043 to 0044 account-safe inventory migration",
    )
    parser.add_argument("--upgrade", action="store_true", help="apply 0041 after all gates pass")
    parser.add_argument("--postflight", action="store_true", help="run read-only postflight for 0042")
    parser.add_argument(
        "--acknowledge-no-backup",
        action="store_true",
        help="with --quota-0041, require PROCEED-WITHOUT-BACKUP instead of backup verification",
    )
    args = parser.parse_args(argv)
    if sum((
        args.quota_0041,
        args.quota_0042,
        args.held_artwork_0043,
        args.multi_account_inventory_0044,
    )) > 1:
        parser.error("Choose only one quota/B2 API migration")
    if args.rollout and (args.quota_0041 or args.quota_0042 or args.held_artwork_0043 or args.multi_account_inventory_0044 or args.upgrade or args.postflight):
        parser.error("--rollout cannot be combined with a quota migration")
    if args.acknowledge_no_backup and not (args.quota_0041 or args.quota_0042 or args.held_artwork_0043 or args.multi_account_inventory_0044):
        parser.error("--acknowledge-no-backup requires a quota migration")
    if args.postflight and not (args.quota_0042 or args.held_artwork_0043 or args.multi_account_inventory_0044):
        parser.error("--postflight requires a selected 0042, 0043, or 0044 migration")
    if args.postflight and args.upgrade:
        parser.error("--postflight cannot be combined with --upgrade")
    if args.postflight and args.acknowledge_no_backup:
        parser.error("--acknowledge-no-backup is only for preflight or upgrade")
    if args.quota_0041 or args.quota_0042 or args.held_artwork_0043 or args.multi_account_inventory_0044:
        from scripts import interactive_quota_migration

        quota_args = ["--upgrade"] if args.upgrade else []
        if args.quota_0042:
            quota_args.append("--transfer-0042")
        if args.held_artwork_0043:
            quota_args.append("--held-artwork-0043")
        if args.multi_account_inventory_0044:
            quota_args.append("--multi-account-inventory-0044")
        if args.postflight:
            quota_args.append("--postflight")
        if args.acknowledge_no_backup:
            quota_args.append("--acknowledge-no-backup")
        return interactive_quota_migration.main(quota_args)
    if args.upgrade:
        parser.error("--upgrade requires a migration selection")
    try:
        if args.rollout:
            if not sys.stdin.isatty():
                raise LauncherBlocked("Rollout requires an interactive terminal")
            rollout(_environment())
            return 0
        print("Guarded production migration: 0039_b2_artwork_mappings → 0040_atomic_artwork_tombstones")
        print("Read-only preflight only. This launcher cannot apply the migration.")
        print("B2 and artwork stay disabled in the local runner; credentials are entered without echo.")
        if _ask("Type MIGRATE-PRODUCTION to continue: ") != "MIGRATE-PRODUCTION":
            print("Stopped.")
            return 1

        env = _environment()
        print("Verifying production API health and storage-writer pause...")
        _verify_service_health_and_writer_pause()
        print("Running read-only preflight...")
        if _run_read_only_preflight(env) != 0:
            return 1
        print("Read-only preflight passed. Stopped before migration apply.")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nStopped; no further migration step was started.", file=sys.stderr)
        return 130
    except (LauncherBlocked, core.MigrationBlocked) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1


    except Exception as exc:
        print(f"Stopped: {type(exc).__name__}. Check recovery settings before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
