"""Fail-closed, explicitly authorized production Alembic upgrade runner."""

from __future__ import annotations

import argparse
import itertools
import os
import re
import sys
import traceback
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool

from scripts.upload_job_security import (
    UPLOAD_JOB_PROCESSING_SIGNATURES,
    UPLOAD_JOB_WRITER_LOCK_ID,
    verify_upload_job_processing_acl,
    verify_upload_job_role_memberships,
    verify_upload_job_writer_gate,
)

ROOT = Path(__file__).resolve().parents[1]
START_REVISION = "0045_recording_upload_recovery"
TARGET_REVISION = "0046_account_rls_remediation"
FOLLOWUP_START_REVISION = "0047_recording_claim_guards"
FOLLOWUP_TARGET_REVISION = "0048_track_cover_cache_reader"
UPLOAD_QUEUE_START_REVISION = "0048_track_cover_cache_reader"
UPLOAD_QUEUE_TARGET_REVISION = "0049_upload_queue_reconciliation"
UPLOAD_QUEUE_FUNCTIONS = (
    "vervfy_storage.claim_upload_job(integer,integer)",
    "vervfy_storage.renew_upload_job_lease(text,text,uuid,integer)",
    "vervfy_storage.release_upload_job_lease(text,text,uuid)",
)
UPLOAD_JOB_WORKER_ACCESS_SIGNATURES = UPLOAD_JOB_PROCESSING_SIGNATURES
UPLOAD_RECOVERY_START_REVISION = "0049_upload_queue_reconciliation"
UPLOAD_RECOVERY_TARGET_REVISION = "0051_supabase_upload_recon"
UPLOAD_ACCESS_START_REVISION = "0051_supabase_upload_recon"
UPLOAD_ACCESS_TARGET_REVISION = "0052_upload_job_access"
UPLOAD_WORKER_ACCESS_START_REVISION = "0052_upload_job_access"
UPLOAD_WORKER_ACCESS_TARGET_REVISION = "0053_upload_job_worker"
TRACK_LOOKUP_TARGET_REVISION = "0054_b2_track_lookup_requires_live_track"
LISTENING_DURATION_TARGET_REVISION = "0055_listening_duration"
CLEANUP_GATE_TARGET_REVISION = "0056_managed_storage_cleanup_gate"
ACCOUNT_DELETION_START_REVISION = CLEANUP_GATE_TARGET_REVISION
ACCOUNT_DELETION_OUTBOX_TARGET_REVISION = "0057_b2_account_deletion_outbox"
ACCOUNT_DELETION_PERMISSIONS_START_REVISION = ACCOUNT_DELETION_OUTBOX_TARGET_REVISION
ACCOUNT_DELETION_TARGET_REVISION = "0058_storage_cleanup_api_permissions"
ACCOUNT_DELETION_CLAIMS_START_REVISION = "0059_b2_deletion_claim_scope"
ACCOUNT_DELETION_CLAIMS_TARGET_REVISION = "0060_b2_deletion_item_scoped_claims"
ACCOUNT_DELETION_REPLAY_START_REVISION = ACCOUNT_DELETION_CLAIMS_TARGET_REVISION
ACCOUNT_DELETION_REPLAY_TARGET_REVISION = "0061_b2_deletion_held_item_replay"
ACCOUNT_DELETION_SCOPE_START_REVISION = ACCOUNT_DELETION_REPLAY_TARGET_REVISION
ACCOUNT_DELETION_SCOPE_TARGET_REVISION = "0062_b2_deletion_all_accounts"
ACCOUNT_DELETION_UPLOAD_LOCK_START_REVISION = ACCOUNT_DELETION_SCOPE_TARGET_REVISION
ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION = (
    "0063_upload_finalization_deletion_lock"
)
ACCOUNT_DELETION_OWNER_GUARD_START_REVISION = (
    ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION
)
ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION = (
    "0064_protect_owner_a_account_deletion"
)
ACCOUNT_DELETION_MAINTAINER_GUARD_START_REVISION = (
    ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION
)
ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION = (
    "0065_protect_maintainer_storage_queue"
)
ACCOUNT_DELETION_RECOVERY_START_REVISION = (
    ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION
)
ACCOUNT_DELETION_RECOVERY_TARGET_REVISION = "0066_terminal_cleanup_recovery"
ACCOUNT_DELETION_AUDIT_START_REVISION = (
    ACCOUNT_DELETION_RECOVERY_TARGET_REVISION
)
ACCOUNT_DELETION_AUDIT_TARGET_REVISION = (
    "0067_auditable_account_cleanup_holds"
)
ACCOUNT_DELETION_FOLLOWUP_TARGETS = (
    ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION,
    ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION,
    ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION,
    ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
    ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
)
ACCOUNT_DELETION_FOLLOWUP_STARTS = {
    ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION:
        ACCOUNT_DELETION_UPLOAD_LOCK_START_REVISION,
    ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION:
        ACCOUNT_DELETION_OWNER_GUARD_START_REVISION,
    ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION:
        ACCOUNT_DELETION_MAINTAINER_GUARD_START_REVISION,
    ACCOUNT_DELETION_RECOVERY_TARGET_REVISION:
        ACCOUNT_DELETION_RECOVERY_START_REVISION,
    ACCOUNT_DELETION_AUDIT_TARGET_REVISION:
        ACCOUNT_DELETION_AUDIT_START_REVISION,
}
PROTECTED_B2_DELETION_OWNER = "b9bebd0b06e541d6889224e6e9fb88a6"
WRITER_DRAIN_TARGETS = (
    UPLOAD_QUEUE_TARGET_REVISION,
    UPLOAD_RECOVERY_TARGET_REVISION,
    UPLOAD_ACCESS_TARGET_REVISION,
    UPLOAD_WORKER_ACCESS_TARGET_REVISION,
)
AUTHORIZATIONS = (
    TARGET_REVISION,
    FOLLOWUP_TARGET_REVISION,
    UPLOAD_QUEUE_TARGET_REVISION,
    UPLOAD_RECOVERY_TARGET_REVISION,
    UPLOAD_ACCESS_TARGET_REVISION,
    UPLOAD_WORKER_ACCESS_TARGET_REVISION,
    TRACK_LOOKUP_TARGET_REVISION,
    LISTENING_DURATION_TARGET_REVISION,
    CLEANUP_GATE_TARGET_REVISION,
    ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
    ACCOUNT_DELETION_TARGET_REVISION,
    ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
    ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
    ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
    *ACCOUNT_DELETION_FOLLOWUP_TARGETS,
)
AUTHORIZATION = TARGET_REVISION
AUTHORIZATION_TTL = timedelta(minutes=15)
EXPECTED_MIGRATION_COUNTS = {
    TARGET_REVISION: 46,
    FOLLOWUP_TARGET_REVISION: 48,
    UPLOAD_QUEUE_TARGET_REVISION: 49,
    "0050_upload_retry_backoff": 50,
    "0051_supabase_upload_recon": 51,
    UPLOAD_ACCESS_TARGET_REVISION: 52,
    UPLOAD_WORKER_ACCESS_TARGET_REVISION: 53,
    TRACK_LOOKUP_TARGET_REVISION: 54,
    LISTENING_DURATION_TARGET_REVISION: 55,
    CLEANUP_GATE_TARGET_REVISION: 56,
    ACCOUNT_DELETION_OUTBOX_TARGET_REVISION: 57,
    ACCOUNT_DELETION_TARGET_REVISION: 58,
    "0059_b2_deletion_claim_scope": 59,
    ACCOUNT_DELETION_CLAIMS_TARGET_REVISION: 60,
    ACCOUNT_DELETION_REPLAY_TARGET_REVISION: 61,
    ACCOUNT_DELETION_SCOPE_TARGET_REVISION: 62,
    ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION: 63,
    ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION: 64,
    ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION: 65,
    ACCOUNT_DELETION_RECOVERY_TARGET_REVISION: 66,
    ACCOUNT_DELETION_AUDIT_TARGET_REVISION: 67,
}
STAGING_PROJECT_REF = "xgqvwqogdtktgfuubzwk"
PRODUCTION_PROJECT_REF = "llxmskxxchpmeavorusj"
PRODUCTION_MIGRATION_ROLE = "vervfy_prod_migrator"
SESSION_POOLER_HOST = "aws-0-us-east-2.pooler.supabase.com"
PROJECT_REF_PATTERN = re.compile(r"[a-z0-9]{20}\Z")
HELD_B2_DELETION_OWNER = "9db0e131461940ec9d3fc22654e13346"
REQUIRED_TABLES = (
    "users",
    "tracks",
    "favorites",
    "playlists",
    "playlist_tracks",
    "upload_jobs",
    "artist_photos",
    "track_listens",
    "artist_images",
    "track_cover_cache",
)
FORBIDDEN_PG_ENV = (
    "PGHOST",
    "PGPORT",
    "PGDATABASE",
    "PGUSER",
    "PGPASSWORD",
    "PGOPTIONS",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGSSLMODE",
)
MIGRATION_LOCK_ID = 0x564552564659


class MigrationBlocked(RuntimeError):
    """A missing or mismatched prerequisite that must stop the operation."""


@dataclass(frozen=True)
class ProductionTarget:
    url: URL
    project_ref: str
    database: str
    username: str
    connection_mode: str = "direct"


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise MigrationBlocked(f"Required setting {name} is missing")
    return value


def load_target(env: Mapping[str, str] | None = None) -> ProductionTarget:
    values = os.environ if env is None else env
    if values.get("VERVFY_ENVIRONMENT", "").strip().lower() != "production":
        raise MigrationBlocked("VERVFY_ENVIRONMENT must be exactly production")
    for name in ("DATABASE_URL", "MIGRATION_DATABASE_URL"):
        if values.get(name, "").strip():
            raise MigrationBlocked(
                f"Unset {name}; use only VERVFY_PRODUCTION_DATABASE_URL"
            )
    for name in FORBIDDEN_PG_ENV:
        if values.get(name, "").strip():
            raise MigrationBlocked(f"Unset {name}; libpq overrides are not allowed")

    pgsslrootcert = Path(_required(values, "PGSSLROOTCERT"))
    if not pgsslrootcert.is_absolute():
        raise MigrationBlocked(
            "PGSSLROOTCERT must be an absolute readable CA bundle path"
        )
    try:
        resolved_pgsslrootcert = pgsslrootcert.resolve(strict=True)
    except (OSError, RuntimeError):
        raise MigrationBlocked("PGSSLROOTCERT is unavailable") from None
    if not resolved_pgsslrootcert.is_file() or not os.access(
        resolved_pgsslrootcert, os.R_OK
    ):
        raise MigrationBlocked(
            "PGSSLROOTCERT must be an absolute readable CA bundle path"
        )

    project_ref = _required(values, "VERVFY_PRODUCTION_PROJECT_REF")
    if (
        PROJECT_REF_PATTERN.fullmatch(project_ref) is None
        or project_ref == STAGING_PROJECT_REF
        or project_ref != PRODUCTION_PROJECT_REF
    ):
        raise MigrationBlocked("Production Supabase project reference is not approved")

    database = _required(values, "VERVFY_PRODUCTION_EXPECTED_DATABASE")
    username = _required(values, "VERVFY_PRODUCTION_EXPECTED_USER")
    connection_mode = values.get("VERVFY_PRODUCTION_CONNECTION_MODE", "direct")
    if connection_mode not in ("direct", "session"):
        raise MigrationBlocked(
            "VERVFY_PRODUCTION_CONNECTION_MODE must be direct or session"
        )
    if database != "postgres":
        raise MigrationBlocked("Expected production database must be postgres")
    if username != PRODUCTION_MIGRATION_ROLE:
        raise MigrationBlocked(
            "Expected production user must be the restricted migration role"
        )

    raw_url = _required(values, "VERVFY_PRODUCTION_DATABASE_URL")
    try:
        url = make_url(raw_url)
    except (ArgumentError, TypeError, ValueError):
        raise MigrationBlocked("VERVFY_PRODUCTION_DATABASE_URL is invalid") from None
    expected_host = (
        f"db.{project_ref}.supabase.co"
        if connection_mode == "direct"
        else SESSION_POOLER_HOST
    )
    expected_url_username = (
        username if connection_mode == "direct" else f"{username}.{project_ref}"
    )
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != expected_host
        or url.port != 5432
        or url.database != database
        or url.username != expected_url_username
        or not url.password
    ):
        endpoint = "direct" if connection_mode == "direct" else "Session Pooler"
        raise MigrationBlocked(
            f"Production URL must match the configured {endpoint} host, database, "
            "port, and migration login"
        )

    ca_file = Path(_required(values, "VERVFY_PRODUCTION_CA_FILE"))
    try:
        resolved_ca = ca_file.resolve(strict=True)
    except OSError:
        raise MigrationBlocked("VERVFY_PRODUCTION_CA_FILE is unavailable") from None
    if not resolved_ca.is_file() or not os.access(resolved_ca, os.R_OK):
        raise MigrationBlocked("VERVFY_PRODUCTION_CA_FILE must be a readable CA bundle")
    if resolved_pgsslrootcert != resolved_ca:
        raise MigrationBlocked("PGSSLROOTCERT must match VERVFY_PRODUCTION_CA_FILE")
    query = dict(url.query)
    if (
        set(query) != {"sslmode", "sslrootcert"}
        or query.get("sslmode") != "verify-full"
        or Path(query.get("sslrootcert", "")).resolve() != resolved_ca
    ):
        raise MigrationBlocked(
            "Production URL must set sslmode=verify-full and the configured CA bundle"
        )
    return ProductionTarget(url, project_ref, database, username, connection_mode)


def validate_authorization(expires_at: str, *, now: datetime | None = None) -> None:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", expires_at) is None:
        raise MigrationBlocked(
            "Authorization expiry must be UTC RFC3339 seconds ending in Z"
        )
    try:
        expiry = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise MigrationBlocked(
            "Authorization expiry is not a valid UTC timestamp"
        ) from None
    current = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if expiry <= current or expiry > current + AUTHORIZATION_TTL:
        raise MigrationBlocked(
            "Authorization must be active and expire within 15 minutes"
        )


def validate_migration_chain(target_revision: str = TARGET_REVISION) -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    if target_revision not in AUTHORIZATIONS:
        raise MigrationBlocked("Production migration target is not approved")
    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    chain = list(script.walk_revisions())
    repository_head = chain[0].revision if chain else None
    expected_repository_head_suffixes = {
        TARGET_REVISION: (
            TARGET_REVISION,
            FOLLOWUP_TARGET_REVISION,
            UPLOAD_QUEUE_TARGET_REVISION,
            "0050_upload_retry_backoff",
            "0051_supabase_upload_recon",
            UPLOAD_ACCESS_TARGET_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            "0055_listening_duration",
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        FOLLOWUP_TARGET_REVISION: (
            FOLLOWUP_TARGET_REVISION,
            UPLOAD_QUEUE_TARGET_REVISION,
            "0050_upload_retry_backoff",
            "0051_supabase_upload_recon",
            UPLOAD_ACCESS_TARGET_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            "0055_listening_duration",
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        UPLOAD_QUEUE_TARGET_REVISION: (
            UPLOAD_QUEUE_TARGET_REVISION,
            "0050_upload_retry_backoff",
            "0051_supabase_upload_recon",
            UPLOAD_ACCESS_TARGET_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            "0055_listening_duration",
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        UPLOAD_RECOVERY_TARGET_REVISION: (
            UPLOAD_RECOVERY_TARGET_REVISION,
            UPLOAD_ACCESS_TARGET_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            "0055_listening_duration",
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        UPLOAD_ACCESS_TARGET_REVISION: (
            UPLOAD_ACCESS_TARGET_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            "0055_listening_duration",
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        UPLOAD_WORKER_ACCESS_TARGET_REVISION: (
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            "0055_listening_duration",
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        TRACK_LOOKUP_TARGET_REVISION: (
            TRACK_LOOKUP_TARGET_REVISION,
            LISTENING_DURATION_TARGET_REVISION,
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        LISTENING_DURATION_TARGET_REVISION: (
            LISTENING_DURATION_TARGET_REVISION,
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        CLEANUP_GATE_TARGET_REVISION: (
            CLEANUP_GATE_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
            "0058_storage_cleanup_api_permissions",
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        ACCOUNT_DELETION_OUTBOX_TARGET_REVISION: (
            ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
            ACCOUNT_DELETION_TARGET_REVISION,
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        ACCOUNT_DELETION_TARGET_REVISION: (
            ACCOUNT_DELETION_TARGET_REVISION,
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        ACCOUNT_DELETION_CLAIMS_TARGET_REVISION: (
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        ACCOUNT_DELETION_REPLAY_TARGET_REVISION: (
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
        ACCOUNT_DELETION_SCOPE_TARGET_REVISION: (
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
        ),
    }
    latest_deletion_revisions = ACCOUNT_DELETION_FOLLOWUP_TARGETS
    for supported_target in tuple(expected_repository_head_suffixes):
        expected_repository_head_suffixes[supported_target] += (
            latest_deletion_revisions
        )
    for index, supported_target in enumerate(latest_deletion_revisions):
        expected_repository_head_suffixes[supported_target] = (
            latest_deletion_revisions[index:]
        )
    expected_repository_heads = expected_repository_head_suffixes.get(target_revision)
    expected_count = EXPECTED_MIGRATION_COUNTS.get(repository_head)
    if (
        script.get_heads() != [repository_head]
        or expected_repository_heads is None
        or len(chain) != expected_count
        or not chain
        or chain[0].revision != repository_head
        or chain[-1].down_revision is not None
        or target_revision not in {revision.revision for revision in chain}
    ):
        raise MigrationBlocked(
            "Local Alembic history must be the reviewed linear chain containing "
            f"{target_revision}"
        )
    if any(
        newer.down_revision != older.revision for newer, older in itertools.pairwise(chain)
    ):
        raise MigrationBlocked("Local Alembic history is not a single linear chain")
    target = script.get_revision(target_revision)
    expected_parent = {
        TARGET_REVISION: START_REVISION,
        FOLLOWUP_TARGET_REVISION: FOLLOWUP_START_REVISION,
        UPLOAD_QUEUE_TARGET_REVISION: UPLOAD_QUEUE_START_REVISION,
        UPLOAD_RECOVERY_TARGET_REVISION: "0050_upload_retry_backoff",
        UPLOAD_ACCESS_TARGET_REVISION: UPLOAD_ACCESS_START_REVISION,
        UPLOAD_WORKER_ACCESS_TARGET_REVISION: UPLOAD_WORKER_ACCESS_START_REVISION,
        TRACK_LOOKUP_TARGET_REVISION: UPLOAD_WORKER_ACCESS_TARGET_REVISION,
        LISTENING_DURATION_TARGET_REVISION: TRACK_LOOKUP_TARGET_REVISION,
        CLEANUP_GATE_TARGET_REVISION: LISTENING_DURATION_TARGET_REVISION,
        ACCOUNT_DELETION_OUTBOX_TARGET_REVISION: ACCOUNT_DELETION_START_REVISION,
        ACCOUNT_DELETION_TARGET_REVISION: ACCOUNT_DELETION_PERMISSIONS_START_REVISION,
        ACCOUNT_DELETION_CLAIMS_TARGET_REVISION: ACCOUNT_DELETION_CLAIMS_START_REVISION,
        ACCOUNT_DELETION_REPLAY_TARGET_REVISION: ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
        ACCOUNT_DELETION_SCOPE_TARGET_REVISION: ACCOUNT_DELETION_SCOPE_START_REVISION,
        **ACCOUNT_DELETION_FOLLOWUP_STARTS,
    }[target_revision]
    if target.down_revision != expected_parent:
        raise MigrationBlocked("Production migration target has an unexpected parent")


def _check_role_graph(connection: Connection, migration_user: str) -> None:
    from supabase_role_memberships import (
        assert_member_memberships,
        assert_role_memberships,
    )

    owner = "vervfy_identity_lookup_owner"
    executor = "vervfy_identity_lookup"
    lookup_login = "google_auth_lookup"
    roles = connection.execute(
        text("""
            SELECT rolname, rolcanlogin, rolsuper, rolbypassrls, rolcreatedb,
                   rolcreaterole, rolreplication, rolinherit
            FROM pg_catalog.pg_roles
            WHERE rolname IN (:owner, :executor, :lookup_login)
        """),
        {"owner": owner, "executor": executor, "lookup_login": lookup_login},
    ).all()
    by_name = {row.rolname: row for row in roles}
    for role_name in (owner, executor):
        row = by_name.get(role_name)
        if row is None or any(row[1:]):
            raise MigrationBlocked(f"Restricted NOLOGIN role {role_name} is not ready")
    login = by_name.get(lookup_login)
    if (
        login is None
        or not login.rolcanlogin
        or any(login[index] for index in range(2, 8))
    ):
        raise MigrationBlocked(f"Restricted lookup login {lookup_login} is not ready")

    assert_role_memberships(
        connection, owner, [(migration_user, "postgres", False, False, True)]
    )
    assert_member_memberships(connection, owner, [])
    assert_role_memberships(
        connection, executor, [(lookup_login, "postgres", False, True, False)]
    )
    assert_role_memberships(connection, lookup_login, [])
    assert_member_memberships(
        connection, lookup_login, [(executor, "postgres", False, True, False)]
    )
    has_set_membership = connection.execute(
        text("SELECT pg_catalog.pg_has_role(current_user, :owner, 'SET')"),
        {"owner": owner},
    ).scalar_one()
    if not has_set_membership:
        raise MigrationBlocked("Migration login cannot SET ROLE to the lookup owner")

    unexpected_access = connection.execute(
        text("""
            SELECT r.rolname
            FROM pg_catalog.pg_roles r
            WHERE r.oid NOT IN (
                'vervfy_identity_lookup'::regrole,
                'google_auth_lookup'::regrole
            )
              AND NOT r.rolsuper
              AND (
                  pg_catalog.pg_has_role(r.oid, 'vervfy_identity_lookup', 'USAGE')
                  OR pg_catalog.pg_has_role(r.oid, 'vervfy_identity_lookup', 'SET')
              )
            LIMIT 1
        """)
    ).first()
    if unexpected_access:
        raise MigrationBlocked(
            f"Unexpected role can access lookup capability: {unexpected_access.rolname}"
        )


def _verify_client_tls(connection: Connection) -> None:
    """Require negotiated TLS on this SQLAlchemy connection's psycopg socket."""
    # pg_stat_ssl describes the database backend's transport, which may be the
    # pooler-to-database hop. libpq reports the runner's actual transport for
    # both direct and Session Pooler connections. URL sslmode is not evidence.
    try:
        tls = connection.connection.driver_connection.pgconn.ssl_in_use
    except Exception:  # noqa: BLE001 - fail closed without exposing driver details
        raise MigrationBlocked(
            "Client-side PostgreSQL TLS verification evidence is unavailable"
        ) from None
    if tls is False:
        raise MigrationBlocked("PostgreSQL connection did not negotiate TLS")
    if tls is not True:
        raise MigrationBlocked(
            "Client-side PostgreSQL TLS verification evidence is unavailable"
        )


def _check_recording_guard_functions(connection: Connection) -> None:
    signatures = (
        "vervfy_storage.begin_recording_upload(text,text,text,double precision,text,bigint,text,text,text,bigint)",
        "vervfy_storage.release_recording_upload(text,uuid)",
    )
    functions = connection.execute(
        text("""
            SELECT requested.signature,
                   p.oid IS NOT NULL AS exists,
                   CASE WHEN p.oid IS NOT NULL
                        THEN pg_catalog.pg_get_userbyid(p.proowner) END AS owner,
                   COALESCE(p.prosecdef,false) AS security_definer,
                   p.proconfig,
                   CASE WHEN p.oid IS NOT NULL
                        THEN pg_catalog.pg_get_function_result(p.oid) END AS result,
                   COALESCE(p.proretset,false) AS returns_set,
                   p.provolatile,
                   language.lanname AS language
            FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
            LEFT JOIN LATERAL pg_catalog.to_regprocedure(requested.signature) proc
              ON true
            LEFT JOIN pg_catalog.pg_proc AS p ON p.oid=proc.oid
            LEFT JOIN pg_catalog.pg_language AS language ON language.oid=p.prolang
        """),
        {"signatures": list(signatures)},
    ).all()
    expected_results = (
        (
            "TABLE(object_id uuid, object_path text, reservation_token uuid, "
            "lease_token uuid, provider_id text)"
        ),
        "void",
    )
    if len(functions) != len(signatures):
        raise MigrationBlocked("Recording claim guard functions are missing")
    for row, expected_result in zip(functions, expected_results):
        settings = tuple(re.sub(r"\s+", "", value) for value in (row.proconfig or ()))
        if (
            not row.exists
            or row.owner != "vervfy_storage_lifecycle_owner"
            or not row.security_definer
            or settings != ("search_path=pg_catalog,pg_temp",)
            or re.sub(r"\s+", "", row.result or "")
            != re.sub(r"\s+", "", expected_result)
            or row.returns_set != (row.signature == signatures[0])
            or row.provolatile != "v"
            or row.language != "plpgsql"
        ):
            raise MigrationBlocked(
                f"Recording claim guard function contract differs: {row.signature}"
            )

    acl_rows = connection.execute(
        text("""
            SELECT requested.signature,
                   CASE WHEN acl.grantee=0 THEN 'PUBLIC'
                        ELSE grantee.rolname END AS grantee,
                   grantor.rolname AS grantor,
                   acl.privilege_type,
                   acl.is_grantable
            FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
            JOIN LATERAL pg_catalog.to_regprocedure(requested.signature) proc
              ON true
            JOIN pg_catalog.pg_proc AS p ON p.oid=proc.oid
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    p.proacl,
                    pg_catalog.acldefault('f'::"char",p.proowner)
                )
            ) AS acl
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
        """),
        {"signatures": list(signatures)},
    ).all()
    expected_acls = {
        (signature, grantee, "vervfy_storage_lifecycle_owner", "EXECUTE", False)
        for signature in signatures
        for grantee in ("vervfy_storage_lifecycle_owner", "app_runtime")
    }
    if {tuple(row) for row in acl_rows} != expected_acls:
        raise MigrationBlocked("Recording claim guard function grants are not exact")

    schema_facts = connection.execute(
        text("""
            SELECT n.nspowner=current_user::regrole,
                   has_schema_privilege(current_user,n.oid,'CREATE')
            FROM pg_catalog.pg_namespace AS n
            WHERE n.nspname='vervfy_storage'
        """)
    ).one_or_none()
    if schema_facts is None or tuple(schema_facts) != (True, True):
        raise MigrationBlocked(
            "Migration login must own vervfy_storage and be able to grant its "
            "temporary CREATE privilege"
        )


def _check_upload_queue_roles(connection: Connection) -> None:
    roles = (
        connection.execute(
            text("""
            SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolbypassrls,
                   rolcreatedb,rolcreaterole,rolreplication
            FROM pg_catalog.pg_roles
            WHERE rolname IN (
                'vervfy_storage_lifecycle_owner','storage_cleanup_worker'
            )
        """)
        )
        .mappings()
        .all()
    )
    by_name = {row["rolname"]: row for row in roles}
    owner = by_name.get("vervfy_storage_lifecycle_owner")
    worker = by_name.get("storage_cleanup_worker")
    role_columns = (
        "rolcanlogin",
        "rolinherit",
        "rolsuper",
        "rolbypassrls",
        "rolcreatedb",
        "rolcreaterole",
        "rolreplication",
    )
    owner_facts = tuple(owner[name] for name in role_columns) if owner else None
    worker_facts = tuple(worker[name] for name in role_columns) if worker else None
    if owner_facts != (False, False, False, False, False, False, False):
        raise MigrationBlocked(
            "The reviewed storage lifecycle owner role is missing or unsafe"
        )
    if worker_facts != (True, False, False, False, False, False, False):
        raise MigrationBlocked(
            "storage_cleanup_worker must be LOGIN NOINHERIT without elevated privileges"
        )
    if not connection.execute(
        text("""
            SELECT pg_catalog.pg_has_role(
                current_user,'vervfy_storage_lifecycle_owner','SET'
            )
        """)
    ).scalar_one():
        raise MigrationBlocked(
            "Migration login cannot SET ROLE to vervfy_storage_lifecycle_owner"
        )
    if connection.execute(
        text("""
            SELECT pg_catalog.has_table_privilege(
                'storage_cleanup_worker','public.upload_jobs',
                'SELECT,INSERT,UPDATE,DELETE'
            ) OR pg_catalog.has_any_column_privilege(
                'storage_cleanup_worker','public.upload_jobs',
                'SELECT,INSERT,UPDATE'
            )
        """)
    ).scalar_one():
        raise MigrationBlocked(
            "storage_cleanup_worker must not have direct upload_jobs access"
        )
    try:
        verify_upload_job_role_memberships(connection)
    except RuntimeError as exc:
        raise MigrationBlocked(str(exc)) from exc


def _check_upload_recovery_preflight(connection: Connection) -> None:
    _check_upload_queue_roles(connection)
    _check_recording_guard_functions(connection)

    installed = connection.execute(
        text("""
            SELECT
                EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid='public.upload_jobs'::regclass
                      AND attname='retry_not_before'
                      AND attnum>0 AND NOT attisdropped
                ) AS retry_column,
                EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid='vervfy_storage.objects'::regclass
                      AND attname='expected_sha256'
                      AND attnum>0 AND NOT attisdropped
                ) AS digest_column,
                EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid='vervfy_storage.objects'::regclass
                      AND attname='integrity_state'
                      AND attnum>0 AND NOT attisdropped
                ) AS integrity_column,
                EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid='vervfy_storage.objects'::regclass
                      AND attname='reconcile_lease_until'
                      AND attnum>0 AND NOT attisdropped
                ) AS lease_column
        """)
    ).one()
    if any(installed):
        raise MigrationBlocked(
            "0050/0051 schema objects already exist at the required 0049 source"
        )

    from scripts import storage_production_migration

    storage_production_migration._check_storage_acl_inventory(
        connection,
        owner="vervfy_storage_lifecycle_owner",
        executor="vervfy_storage_cleanup",
        worker="storage_cleanup_worker",
    )


def _check_upload_access_preflight(connection: Connection) -> None:
    _check_upload_queue_roles(connection)
    _check_recording_guard_functions(connection)

    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [UPLOAD_ACCESS_START_REVISION]:
        raise MigrationBlocked("Upload access migration requires the exact 0051 source")

    columns = connection.execute(
        text("""
            SELECT table_schema||'.'||table_name||'.'||column_name
            FROM information_schema.columns
            WHERE (table_schema='public' AND table_name='upload_jobs'
                   AND column_name='retry_not_before')
               OR (table_schema='vervfy_storage' AND table_name='objects'
                   AND column_name IN (
                       'expected_sha256','integrity_state','reconcile_lease_until'
                   ))
        """)
    ).scalars().all()
    if set(columns) != {
        "public.upload_jobs.retry_not_before",
        "vervfy_storage.objects.expected_sha256",
        "vervfy_storage.objects.integrity_state",
        "vervfy_storage.objects.reconcile_lease_until",
    }:
        raise MigrationBlocked("Upload access migration requires the exact 0051 schema")

    from scripts import storage_production_migration

    storage_production_migration._check_storage_acl_inventory(
        connection,
        owner="vervfy_storage_lifecycle_owner",
        executor="vervfy_storage_cleanup",
        worker="storage_cleanup_worker",
    )


def _check_upload_job_processing_privileges(
    connection: Connection, *, worker_execute: bool
) -> None:
    try:
        verify_upload_job_processing_acl(
            connection, worker_execute=worker_execute
        )
        verify_upload_job_role_memberships(connection)
    except RuntimeError as exc:
        raise MigrationBlocked(str(exc)) from exc

    direct_access = connection.execute(
        text("""
            SELECT
                pg_catalog.has_table_privilege(
                    role_name,'public.upload_jobs',
                    'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                )
                OR pg_catalog.has_any_column_privilege(
                    role_name,'public.upload_jobs',
                    'SELECT,INSERT,UPDATE,REFERENCES'
                )
            FROM unnest(ARRAY['app_runtime','storage_cleanup_worker'])
                 AS roles(role_name)
        """)
    ).scalars().all()
    if len(direct_access) != 2 or any(direct_access):
        raise MigrationBlocked(
            "Runtime and worker must not have direct upload_jobs access"
        )


def _check_upload_job_worker_access_preflight(connection: Connection) -> None:
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [UPLOAD_WORKER_ACCESS_START_REVISION]:
        raise MigrationBlocked(
            "Upload worker privilege migration requires the exact 0052 source"
        )
    _check_upload_queue_roles(connection)
    _check_upload_job_processing_privileges(connection, worker_execute=True)

    from scripts import storage_production_migration

    storage_production_migration._check_storage_acl_inventory(
        connection,
        owner="vervfy_storage_lifecycle_owner",
        executor="vervfy_storage_cleanup",
        worker="storage_cleanup_worker",
    )


def _check_account_deletion_preflight(
    connection: Connection, target_revision: str
) -> None:
    """Verify the exact source revision and least-privilege prerequisites."""
    start_revision = {
        ACCOUNT_DELETION_OUTBOX_TARGET_REVISION: ACCOUNT_DELETION_START_REVISION,
        ACCOUNT_DELETION_TARGET_REVISION: ACCOUNT_DELETION_PERMISSIONS_START_REVISION,
    }[target_revision]
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [start_revision]:
        raise MigrationBlocked(
            f"Account-deletion target requires exact source {start_revision}"
        )

    roles = connection.execute(text("""
        SELECT rolname,rolcanlogin,rolsuper,rolbypassrls,rolcreatedb,
               rolcreaterole,rolreplication,rolinherit
        FROM pg_catalog.pg_roles
        WHERE rolname IN (
            'vervfy_b2_deletion_owner','b2_deletion_worker',
            'vervfy_prod_migrator'
        )
    """)).all()
    by_name = {row.rolname: row for row in roles}
    owner = by_name.get("vervfy_b2_deletion_owner")
    worker = by_name.get("b2_deletion_worker")
    migrator = by_name.get(PRODUCTION_MIGRATION_ROLE)
    if owner is None or tuple(owner[1:]) != (False,False,False,False,False,False,False):
        raise MigrationBlocked("Restricted NOLOGIN B2 deletion owner role is not ready")
    if worker is None or tuple(worker[1:]) != (True,False,False,False,False,False,False):
        raise MigrationBlocked("Restricted B2 deletion worker login is not ready")
    if migrator is None or not migrator.rolcanlogin or any(migrator[i] for i in range(2,7)):
        raise MigrationBlocked("Restricted direct production migration login is not ready")

    memberships = connection.execute(text("""
        SELECT parent.rolname,member.rolname,
               m.admin_option,m.inherit_option,m.set_option
        FROM pg_catalog.pg_auth_members m
        JOIN pg_catalog.pg_roles parent ON parent.oid=m.roleid
        JOIN pg_catalog.pg_roles member ON member.oid=m.member
        WHERE (parent.rolname IN ('vervfy_b2_deletion_owner','b2_deletion_worker')
            OR member.rolname IN ('vervfy_b2_deletion_owner','b2_deletion_worker'))
          AND member.rolname <> 'postgres'
        ORDER BY parent.rolname,member.rolname
    """)).all()
    expected_memberships = [
        ("vervfy_b2_deletion_owner", PRODUCTION_MIGRATION_ROLE, False, False, True)
    ]
    if [tuple(row) for row in memberships] != expected_memberships:
        raise MigrationBlocked("B2 deletion roles have unexpected application memberships")

    ownership = connection.execute(text("""
        SELECT
          (SELECT nspowner=current_user::regrole
             FROM pg_catalog.pg_namespace WHERE nspname='vervfy_b2'),
          (SELECT count(*)=4 AND bool_and(pg_catalog.pg_get_userbyid(c.relowner)=current_user)
             FROM pg_catalog.pg_class c
            WHERE c.oid IN (
              'public.users'::regclass,'vervfy_b2.objects'::regclass,
              'vervfy_b2.track_objects'::regclass,'vervfy_b2.artwork_objects'::regclass
            )),
          pg_catalog.has_schema_privilege('vervfy_b2_deletion_owner','public','USAGE'),
          pg_catalog.pg_has_role(current_user,'vervfy_b2_deletion_owner','SET')
    """)).one()
    if tuple(ownership) != (True, True, True, True):
        raise MigrationBlocked(
            "Migration login must own the B2 schema/ledger and users table, and the deletion owner must be ready"
        )

    connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    cleanup_gate = connection.execute(text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one_or_none()
    connection.exec_driver_sql("RESET ROLE")
    if cleanup_gate is not False:
        raise MigrationBlocked("Supabase physical storage cleanup gate must remain closed")

    if target_revision == ACCOUNT_DELETION_OUTBOX_TARGET_REVISION:
        lifecycle_prerequisites = connection.execute(text("""
            SELECT
              pg_catalog.has_schema_privilege(
                  'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
              ),
              pg_catalog.has_table_privilege(
                  'vervfy_storage_lifecycle_owner',
                  'vervfy_storage.recording_claims','DELETE'
              ),
              pg_catalog.has_schema_privilege(
                  current_user,'vervfy_storage','USAGE'
              ),
              pg_catalog.has_table_privilege(
                  current_user,'vervfy_storage.objects','TRIGGER'
              ),
              EXISTS (
                  SELECT 1 FROM pg_catalog.pg_auth_members m
                  WHERE m.roleid='vervfy_storage_lifecycle_owner'::regrole
                    AND m.member=current_user::regrole
                    AND m.grantor='postgres'::regrole
                    AND NOT m.admin_option
                    AND NOT m.inherit_option
                    AND m.set_option
              )
        """)).one()
        if tuple(lifecycle_prerequisites) != (True, True, True, True, True):
            raise MigrationBlocked(
                "0057 requires the DBA lifecycle CREATE/DELETE grants and existing migration-owner capabilities"
            )

    if target_revision == ACCOUNT_DELETION_TARGET_REVISION:
        connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
        b2_gate = connection.execute(text("""
            SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
        """)).scalar_one_or_none()
        connection.exec_driver_sql("RESET ROLE")
        if b2_gate is not False:
            raise MigrationBlocked("B2 account-deletion gate must remain closed")

        migration = connection.execute(text("""
            SELECT name FROM supabase_migrations.schema_migrations
            WHERE name='storage_cleanup_api_permissions'
            ORDER BY version DESC
            LIMIT 1
        """)).scalar_one_or_none()
        if migration != "storage_cleanup_api_permissions":
            raise MigrationBlocked(
                "The tracked Supabase Storage cleanup permissions migration must be applied between 0057 and 0058"
            )

        lifecycle_ddl = connection.execute(text("""
            SELECT
              pg_catalog.has_schema_privilege(
                  'vervfy_storage_lifecycle_owner','vervfy_storage','USAGE'
              ),
              pg_catalog.has_schema_privilege(
                  'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
              ),
              pg_catalog.has_schema_privilege(
                  'vervfy_storage_lifecycle_owner','public','USAGE'
              ),
              pg_catalog.has_schema_privilege(
                  'vervfy_storage_lifecycle_owner','public','CREATE'
              ),
              pg_catalog.has_schema_privilege(
                  'supabase_auth_admin','public','USAGE'
              ),
              EXISTS (
                  SELECT 1 FROM pg_catalog.pg_auth_members m
                  WHERE m.roleid='vervfy_storage_lifecycle_owner'::regrole
                    AND m.member=current_user::regrole
                    AND m.grantor='postgres'::regrole
                    AND NOT m.admin_option
                    AND NOT m.inherit_option
                    AND m.set_option
              )
        """)).one()
        if tuple(lifecycle_ddl) != (True, True, True, True, True, True):
            raise MigrationBlocked(
                "0058 requires the DBA schema-privilege preflight for the "
                "lifecycle owner and Supabase Auth"
            )


def _verify_b2_account_deletion_outbox_postflight(
    connection: Connection,
) -> None:
    """Verify 0057 installed its outbox and left physical deletion disabled."""
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [ACCOUNT_DELETION_OUTBOX_TARGET_REVISION]:
        raise MigrationBlocked("0057 outbox postflight revision differs")

    connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
    gate = connection.execute(text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one_or_none()
    worker_execute = connection.execute(text("""
        SELECT pg_catalog.has_function_privilege(
            'b2_deletion_worker',
            'vervfy_b2.claim_account_deletion_items(integer,integer)','EXECUTE'
        )
    """)).scalar_one()
    runtime_execute = connection.execute(text("""
        SELECT pg_catalog.has_function_privilege(
            'app_runtime',
            'vervfy_b2.claim_account_deletion_items(integer,integer)','EXECUTE'
        )
    """)).scalar_one()
    connection.exec_driver_sql("RESET ROLE")
    if gate is not False or not worker_execute or runtime_execute:
        raise MigrationBlocked("0057 outbox privileges or closed deletion gate differ")

    storage_trigger = connection.execute(text("""
        SELECT
          EXISTS (
            SELECT 1 FROM pg_catalog.pg_trigger
            WHERE tgrelid='vervfy_storage.objects'::regclass
              AND tgname='storage_account_owner_insert_guard'
              AND NOT tgisinternal
              AND tgenabled <> 'D'
          ),
          pg_catalog.has_function_privilege(
            'vervfy_prod_migrator',
            'vervfy_storage.guard_account_storage_insert()','EXECUTE'
          )
    """)).one()
    if tuple(storage_trigger) != (True, False):
        raise MigrationBlocked(
            "0057 storage insert guard is missing or retains migration EXECUTE"
        )



def _verify_b2_deletion_claim_function_security(
    connection: Connection,
    expected_revision: str,
    *,
    require_gate_closed: bool = True,
) -> None:
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [expected_revision]:
        raise MigrationBlocked("B2 deletion-claim revision differs from the expected boundary")

    if require_gate_closed:
        connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
        gate = connection.execute(text("""
            SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
        """)).scalar_one_or_none()
        connection.exec_driver_sql("RESET ROLE")
        if gate is not False:
            raise MigrationBlocked("B2 account-deletion gate must remain closed")

    rows = connection.execute(text("""
        SELECT p.proname,pg_catalog.pg_get_userbyid(p.proowner),
               p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(
                   'b2_deletion_worker',p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   'app_runtime',p.oid,'EXECUTE'
               )
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2'
          AND p.oid IN (
              pg_catalog.to_regprocedure(
                  'vervfy_b2.claim_account_deletion_items(integer,integer)'
              ),
              pg_catalog.to_regprocedure(
                  'vervfy_b2.refresh_account_deletion_request(uuid)'
              )
          )
        ORDER BY p.proname
    """)).all()
    expected = [
        ("claim_account_deletion_items","vervfy_b2_deletion_owner",True,
         ["search_path=pg_catalog, pg_temp"],True,False),
        ("refresh_account_deletion_request","vervfy_b2_deletion_owner",True,
         ["search_path=pg_catalog, pg_temp"],False,False),
    ]
    if [tuple(row) for row in rows] != expected:
        raise MigrationBlocked(
            "B2 deletion function ownership, SECURITY DEFINER settings, or grants differ"
        )


def _check_b2_deletion_claims_preflight(
    connection: Connection, target_revision: str
) -> None:
    if not connection.execute(text(
        "SELECT pg_catalog.pg_has_role(current_user,'vervfy_b2_deletion_owner','SET')"
    )).scalar_one():
        raise MigrationBlocked("Migration login cannot SET ROLE to B2 deletion owner")
    expected_revision = {
        ACCOUNT_DELETION_CLAIMS_TARGET_REVISION:
            ACCOUNT_DELETION_CLAIMS_START_REVISION,
        ACCOUNT_DELETION_REPLAY_TARGET_REVISION:
            ACCOUNT_DELETION_REPLAY_START_REVISION,
        ACCOUNT_DELETION_SCOPE_TARGET_REVISION:
            ACCOUNT_DELETION_SCOPE_START_REVISION,
        ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION:
            ACCOUNT_DELETION_UPLOAD_LOCK_START_REVISION,
        ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION:
            ACCOUNT_DELETION_OWNER_GUARD_START_REVISION,
        ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION:
            ACCOUNT_DELETION_MAINTAINER_GUARD_START_REVISION,
        ACCOUNT_DELETION_RECOVERY_TARGET_REVISION:
            ACCOUNT_DELETION_RECOVERY_START_REVISION,
        ACCOUNT_DELETION_AUDIT_TARGET_REVISION:
            ACCOUNT_DELETION_AUDIT_START_REVISION,
    }[target_revision]
    _verify_b2_deletion_claim_function_security(
        connection,
        expected_revision,
        require_gate_closed=target_revision in (
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            *ACCOUNT_DELETION_FOLLOWUP_TARGETS,
        ),
    )


def _check_account_deletion_followup_preflight(
    connection: Connection, target_revision: str
) -> None:
    """Check each 0063-0067 source boundary and temporary DBA prerequisites."""
    starts = {
        ACCOUNT_DELETION_UPLOAD_LOCK_TARGET_REVISION:
            ACCOUNT_DELETION_UPLOAD_LOCK_START_REVISION,
        ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION:
            ACCOUNT_DELETION_OWNER_GUARD_START_REVISION,
        ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION:
            ACCOUNT_DELETION_MAINTAINER_GUARD_START_REVISION,
        ACCOUNT_DELETION_RECOVERY_TARGET_REVISION:
            ACCOUNT_DELETION_RECOVERY_START_REVISION,
        ACCOUNT_DELETION_AUDIT_TARGET_REVISION:
            ACCOUNT_DELETION_AUDIT_START_REVISION,
    }
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [starts[target_revision]]:
        raise MigrationBlocked(
            f"{target_revision} requires exact source {starts[target_revision]}"
        )

    role_states = connection.execute(text("""
        SELECT rolname,rolcanlogin,rolsuper,rolbypassrls,rolcreatedb,
               rolcreaterole,rolreplication,rolinherit
          FROM pg_catalog.pg_roles
         WHERE rolname IN (
             'vervfy_storage_lifecycle_owner','vervfy_b2_deletion_owner',
             'storage_cleanup_worker','b2_deletion_worker'
         )
         ORDER BY rolname
    """)).all()
    by_name = {row.rolname: tuple(row[1:]) for row in role_states}
    restricted_owner = (False,False,False,False,False,False,False)
    restricted_worker = (True,False,False,False,False,False,False)
    if (
        by_name.get("vervfy_storage_lifecycle_owner") != restricted_owner
        or by_name.get("vervfy_b2_deletion_owner") != restricted_owner
        or by_name.get("storage_cleanup_worker") != restricted_worker
        or by_name.get("b2_deletion_worker") != restricted_worker
    ):
        raise MigrationBlocked(
            "0063-0067 require restricted lifecycle/deletion owners and worker roles"
        )

    memberships = connection.execute(text("""
        SELECT pg_catalog.pg_has_role(
                   current_user,'vervfy_storage_lifecycle_owner','SET'
               ),
               pg_catalog.pg_has_role(
                   current_user,'vervfy_b2_deletion_owner','SET'
               )
    """)).one()
    if tuple(memberships) != (True,True):
        raise MigrationBlocked(
            "Migration login must be able to SET ROLE to both cleanup owners"
        )
    try:
        _check_upload_queue_roles(connection)
    except RuntimeError as exc:
        raise MigrationBlocked(str(exc)) from exc

    b2_memberships = connection.execute(text("""
        SELECT parent.rolname,member.rolname,
               m.admin_option,m.inherit_option,m.set_option
          FROM pg_catalog.pg_auth_members m
          JOIN pg_catalog.pg_roles parent ON parent.oid=m.roleid
          JOIN pg_catalog.pg_roles member ON member.oid=m.member
         WHERE (parent.rolname IN (
                    'vervfy_b2_deletion_owner','b2_deletion_worker'
                )
             OR member.rolname IN (
                    'vervfy_b2_deletion_owner','b2_deletion_worker'
                ))
           AND member.rolname<>'postgres'
         ORDER BY parent.rolname,member.rolname
    """)).all()
    if [tuple(row) for row in b2_memberships] != [
        ("vervfy_b2_deletion_owner",PRODUCTION_MIGRATION_ROLE,False,False,True)
    ]:
        raise MigrationBlocked(
            "B2 deletion roles have unexpected production memberships"
        )

    b2_schema_owner = connection.execute(text("""
        SELECT pg_catalog.pg_get_userbyid(n.nspowner)=current_user
          FROM pg_catalog.pg_namespace n
         WHERE n.nspname='vervfy_b2'
    """)).scalar_one_or_none()
    if b2_schema_owner is not True:
        raise MigrationBlocked(
            f"{target_revision} requires the migration login to own vervfy_b2"
        )

    gates = []
    for role, schema, table in (
        ("vervfy_storage_lifecycle_owner","vervfy_storage","cleanup_gate"),
        ("vervfy_b2_deletion_owner","vervfy_b2","account_deletion_gate"),
    ):
        connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
        gate = connection.execute(text(
            f"SELECT enabled FROM {schema}.{table} WHERE singleton"
        )).scalar_one_or_none()
        connection.exec_driver_sql("RESET ROLE")
        gates.append(gate)
    if tuple(gates) != (False,False):
        raise MigrationBlocked(
            f"{target_revision} requires both physical cleanup gates closed"
        )

    required_create = [
        ("vervfy_storage_lifecycle_owner","vervfy_storage"),
    ]
    if target_revision in (
        ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
        ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
    ):
        required_create.append(("vervfy_b2_deletion_owner","vervfy_b2"))
    for role, schema in required_create:
        allowed = connection.execute(text("""
            SELECT pg_catalog.has_schema_privilege(:role,:schema,'CREATE')
        """), {"role": role, "schema": schema}).scalar_one()
        if not allowed:
            raise MigrationBlocked(
                f"{target_revision} requires temporary CREATE on {schema} "
                f"for {role}"
            )

    if target_revision in (
        ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
        ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
    ):
        owner_checks = connection.execute(text("""
            SELECT pg_catalog.pg_get_userbyid(c.relowner) AS owner
              FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
             WHERE (n.nspname,c.relname) IN (
                 ('vervfy_storage','cleanup_jobs'),
                 ('vervfy_b2','account_deletion_items')
             )
            UNION
            SELECT pg_catalog.pg_get_userbyid(n.nspowner) AS owner
              FROM pg_catalog.pg_namespace n
             WHERE n.nspname IN ('vervfy_storage','vervfy_b2')
        """)).scalars().all()
        for owner in owner_checks:
            can_set = connection.execute(text("""
                SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')
            """), {"owner": owner}).scalar_one()
            if not can_set:
                raise MigrationBlocked(
                    f"{target_revision} requires temporary SET ROLE access "
                    f"to owner {owner}"
                )


def _verify_b2_deletion_claims_postflight(
    connection: Connection, target_revision: str
) -> None:
    _verify_b2_deletion_claim_function_security(
        connection,
        target_revision,
        require_gate_closed=target_revision in (
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            *ACCOUNT_DELETION_FOLLOWUP_TARGETS,
        ),
    )
    if target_revision == ACCOUNT_DELETION_REPLAY_TARGET_REVISION:
        replay = connection.execute(text("""
            SELECT pg_catalog.pg_get_userbyid(p.proowner),
                   p.prosecdef,p.proconfig,
                   pg_catalog.has_function_privilege(
                       'vervfy_prod_migrator',p.oid,'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'b2_deletion_worker',p.oid,'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'app_runtime',p.oid,'EXECUTE'
                   ),
                   EXISTS (
                       SELECT 1
                       FROM pg_catalog.aclexplode(
                           COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                       ) acl
                       WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   )
            FROM pg_catalog.pg_proc p
            WHERE p.oid=pg_catalog.to_regprocedure(
                'vervfy_b2.requeue_account_deletion_item(uuid,uuid)'
            )
        """)).one_or_none()
        expected = (
            "vervfy_b2_deletion_owner",
            True,
            ["search_path=pg_catalog, pg_temp"],
            True,
            False,
            False,
            False,
        )
        if replay is None or tuple(replay) != expected:
            raise MigrationBlocked(
                "B2 held-item replay function ownership, SECURITY DEFINER settings, or grants differ"
            )
    if target_revision == ACCOUNT_DELETION_SCOPE_TARGET_REVISION:
        definition = connection.execute(text("""
            SELECT pg_catalog.pg_get_functiondef(p.oid)
            FROM pg_catalog.pg_proc p
            WHERE p.oid=pg_catalog.to_regprocedure(
                'vervfy_b2.claim_account_deletion_items(integer,integer)'
            )
        """)).scalar_one()
        normalized_definition = "".join(definition.split())
        if (
            "r.status IN ('pending','processing','held')" not in definition
            or (
                f"r.ownerNOTIN('{PROTECTED_B2_DELETION_OWNER}',"
                f"'{HELD_B2_DELETION_OWNER}')"
                not in normalized_definition
            )
        ):
            raise MigrationBlocked(
                "B2 deletion claims must allow eligible owners except the protected maintainer and held Owner A"
            )
        protection = connection.execute(text("""
            SELECT pg_catalog.pg_get_userbyid(p.proowner),
                   p.prosecdef,p.proconfig,
                   pg_catalog.has_function_privilege(
                       'vervfy_prod_migrator',p.oid,'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'b2_deletion_worker',p.oid,'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'app_runtime',p.oid,'EXECUTE'
                   ),
                   EXISTS (
                       SELECT 1
                         FROM pg_catalog.aclexplode(
                             COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                         ) acl
                        WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   ),
                   EXISTS (
                       SELECT 1
                         FROM pg_catalog.pg_trigger t
                        WHERE t.tgfoid=p.oid
                          AND t.tgrelid='public.users'::regclass
                          AND t.tgname='b2_protect_maintainer_account'
                          AND NOT t.tgisinternal
                   ),
                   pg_catalog.pg_get_functiondef(p.oid)
              FROM pg_catalog.pg_proc p
             WHERE p.oid=pg_catalog.to_regprocedure(
                 'vervfy_b2.protect_maintainer_account()'
             )
        """)).one_or_none()
        if (
            protection is None
            or tuple(protection[:8]) != (
                "vervfy_b2_deletion_owner",
                True,
                ["search_path=pg_catalog, pg_temp"],
                False,
                False,
                False,
                False,
                True,
            )
            or PROTECTED_B2_DELETION_OWNER not in protection[8]
        ):
            raise MigrationBlocked(
                "B2 protected-maintainer account guard or its least-privilege ACL differs"
            )


def _matches_protected_storage_queue_guard(
    definition: str, target_revision: str
) -> bool:
    if target_revision == ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION:
        expected = f"IFactor='{HELD_B2_DELETION_OWNER}'THEN"
    else:
        expected = (
            f"IFactorIN('{PROTECTED_B2_DELETION_OWNER}',"
            f"'{HELD_B2_DELETION_OWNER}')THEN"
        )
    return expected in "".join(definition.split())


def _verify_account_deletion_followup_postflight(
    connection: Connection, target_revision: str
) -> None:
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [target_revision]:
        raise MigrationBlocked(
            f"{target_revision} postflight found a different Alembic revision"
        )

    connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    storage_gate = connection.execute(text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one_or_none()
    connection.exec_driver_sql("RESET ROLE")
    connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
    b2_gate = connection.execute(text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one_or_none()
    connection.exec_driver_sql("RESET ROLE")
    if (storage_gate, b2_gate) != (False,False):
        raise MigrationBlocked(
            f"{target_revision} postflight requires both deletion gates closed"
        )

    worker_functions = (
        (
            "vervfy_storage.claim_next_cleanup()",
            "vervfy_storage_lifecycle_owner",
            "storage_cleanup_worker",
        ),
        (
            "vervfy_b2.mark_account_deletion_deleting(uuid,uuid,uuid)",
            "vervfy_b2_deletion_owner",
            "b2_deletion_worker",
        ),
    )
    for signature, owner, worker in worker_functions:
        acl = connection.execute(text("""
            SELECT pg_catalog.pg_get_userbyid(p.proowner),
                   p.prosecdef,p.proconfig,
                   pg_catalog.has_function_privilege(:worker,p.oid,'EXECUTE'),
                   pg_catalog.has_function_privilege('app_runtime',p.oid,'EXECUTE'),
                   EXISTS (
                       SELECT 1 FROM pg_catalog.aclexplode(
                           COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                       ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                   )
              FROM pg_catalog.pg_proc p
             WHERE p.oid=pg_catalog.to_regprocedure(:signature)
        """), {"worker": worker, "signature": signature}).one_or_none()
        if acl is None or tuple(acl) != (
            owner,True,["search_path=pg_catalog, pg_temp"],True,False,False
        ):
            raise MigrationBlocked(
                f"{target_revision} worker function ACL differs for {signature}"
            )

    storage_claim = connection.execute(text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_storage.claim_next_cleanup()'::regprocedure
        )
    """)).scalar_one()
    compact_claim = "".join(storage_claim.split())
    if (
        "IFsession_user<>'storage_cleanup_worker'THEN" not in compact_claim
        or "IFNOTvervfy_storage.cleanup_gate_is_open()THENRETURN;ENDIF;"
        not in compact_claim
    ):
        raise MigrationBlocked(
            "Supabase cleanup claim worker or closed-gate guard differs"
        )

    finalizer_definitions = connection.execute(text("""
        SELECT p.proname,pg_catalog.pg_get_functiondef(p.oid)
          FROM pg_catalog.pg_proc p
         WHERE p.oid IN (
             pg_catalog.to_regprocedure(
                 'vervfy_storage.advance_upload(uuid,uuid,text)'
             ),
             pg_catalog.to_regprocedure(
                 'vervfy_b2.mark_object_ready(uuid,text)'
             )
         )
    """)).all()
    finalizers = {
        name: "".join(definition.split())
        for name, definition in finalizer_definitions
    }
    if (
        set(finalizers) != {"advance_upload","mark_object_ready"}
        or "hashtextextended(actor,94855734117977)" not in finalizers["advance_upload"]
        or "hashtextextended(actor,94855734117977)" not in finalizers["mark_object_ready"]
        or "vervfy_b2.promote_deleted_upload(actor,p_id,p_version)"
            not in finalizers["mark_object_ready"]
        or "vervfy_storage._queue(p_object,actor)"
            not in finalizers["advance_upload"]
    ):
        raise MigrationBlocked(
            "Upload finalizers do not retain the account-deletion lock/recovery path"
        )

    promotion_acl = connection.execute(text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(
                   'vervfy_storage_lifecycle_owner',p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege('app_runtime',p.oid,'EXECUTE'),
               pg_catalog.has_function_privilege('b2_deletion_worker',p.oid,'EXECUTE'),
               pg_catalog.has_function_privilege('vervfy_prod_migrator',p.oid,'EXECUTE'),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                   ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
               )
          FROM pg_catalog.pg_proc p
         WHERE p.oid=pg_catalog.to_regprocedure(
             'vervfy_b2.promote_deleted_upload(text,uuid,text)'
         )
    """)).one_or_none()
    if promotion_acl is None or tuple(promotion_acl) != (
        "vervfy_b2_deletion_owner",True,["search_path=pg_catalog, pg_temp"],
        True,False,False,False,False,
    ):
        raise MigrationBlocked(
            "B2 exact-version upload promotion helper ACL differs"
        )

    if target_revision in (
        ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION,
        ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION,
        ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
        ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
    ):
        guard_definitions = connection.execute(text("""
            SELECT p.proname,pg_catalog.pg_get_functiondef(p.oid)
              FROM pg_catalog.pg_proc p
             WHERE p.oid IN (
                 pg_catalog.to_regprocedure(
                     'vervfy_storage.queue_account_storage_cleanup(text)'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_b2.enqueue_account_deletion()'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_b2.protect_maintainer_account()'
                 )
             )
        """)).all()
        guards = {
            name: "".join(definition.split())
            for name, definition in guard_definitions
        }
        if (
            not {
                "queue_account_storage_cleanup",
                "enqueue_account_deletion",
                "protect_maintainer_account",
            }.issubset(guards)
            or f"IFOLD.id='{HELD_B2_DELETION_OWNER}'THEN"
                not in guards["enqueue_account_deletion"]
            or f"IFOLD.idIN('{PROTECTED_B2_DELETION_OWNER}',"
                f"'{HELD_B2_DELETION_OWNER}')THEN"
                not in guards["protect_maintainer_account"]
        ):
            raise MigrationBlocked(
                "Owner A account-deletion database guards differ"
            )
        if not _matches_protected_storage_queue_guard(
            guards["queue_account_storage_cleanup"], target_revision
        ):
            raise MigrationBlocked(
                "Protected-account Supabase queue guard differs"
            )

    if target_revision == ACCOUNT_DELETION_RECOVERY_TARGET_REVISION:
        for signature, owner in (
            (
                "vervfy_storage.approve_cleanup_recovery(uuid,text,text)",
                "vervfy_storage_lifecycle_owner",
            ),
            (
                "vervfy_b2.approve_account_deletion_recovery(uuid,uuid,text,text)",
                "vervfy_b2_deletion_owner",
            ),
        ):
            reviewer_acl = connection.execute(text("""
                SELECT pg_catalog.pg_get_userbyid(p.proowner),
                       p.prosecdef,p.proconfig,
                       pg_catalog.has_function_privilege(
                           'vervfy_prod_migrator',p.oid,'EXECUTE'
                       ),
                       pg_catalog.has_function_privilege(
                           'storage_cleanup_worker',p.oid,'EXECUTE'
                       ),
                       pg_catalog.has_function_privilege(
                           'b2_deletion_worker',p.oid,'EXECUTE'
                       ),
                       pg_catalog.has_function_privilege(
                           'app_runtime',p.oid,'EXECUTE'
                       ),
                       EXISTS (
                           SELECT 1 FROM pg_catalog.aclexplode(
                               COALESCE(p.proacl,
                                        pg_catalog.acldefault('f',p.proowner))
                           ) a
                            WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                       )
                  FROM pg_catalog.pg_proc p
                 WHERE p.oid=pg_catalog.to_regprocedure(:signature)
            """), {"signature": signature}).one_or_none()
            if reviewer_acl is None or tuple(reviewer_acl) != (
                owner,True,["search_path=pg_catalog, pg_temp"],
                True,False,False,False,False,
            ):
                raise MigrationBlocked(
                    f"0066 reviewer-only approval ACL differs for {signature}"
                )

    if target_revision == ACCOUNT_DELETION_AUDIT_TARGET_REVISION:
        definitions = connection.execute(text("""
            SELECT p.proname,pg_catalog.pg_get_functiondef(p.oid)
              FROM pg_catalog.pg_proc p
             WHERE p.oid IN (
                 pg_catalog.to_regprocedure(
                     'vervfy_storage.queue_account_storage_cleanup(text)'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_storage._queue(uuid,text)'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_storage.claim_next_cleanup()'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_b2.enqueue_account_deletion()'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_b2.claim_account_deletion_items(integer,integer)'
                 ),
                 pg_catalog.to_regprocedure(
                     'vervfy_b2.retry_account_deletion_item(uuid,uuid,uuid,text,integer)'
                 )
             )
        """)).all()
        functions = {
            name: "".join(definition.split())
            for name, definition in definitions
        }
        required_functions = {
            "queue_account_storage_cleanup",
            "_queue",
            "claim_next_cleanup",
            "enqueue_account_deletion",
            "claim_account_deletion_items",
            "retry_account_deletion_item",
        }
        protected_claim = functions.get("claim_next_cleanup", "")
        if (
            set(functions) != required_functions
            or not all(
                code in functions["queue_account_storage_cleanup"]
                for code in (
                    "legacy_object",
                    "object_reserved",
                    "object_uploading",
                    "object_on_hold",
                )
            )
            or not all(
                code in functions["_queue"]
                for code in (
                    "legacy_object",
                    "object_reserved",
                    "object_uploading",
                    "object_on_hold",
                )
            )
            or not all(
                owner in protected_claim
                for owner in (
                    PROTECTED_B2_DELETION_OWNER,
                    HELD_B2_DELETION_OWNER,
                )
            )
            or protected_claim.count("tenant_idNOTIN(") < 2
            or "source_object_not_ready"
                not in functions["enqueue_account_deletion"]
            or "COALESCE(failure_code,'manual_review')"
                not in functions["claim_account_deletion_items"]
            or "failure_code=p_failure_code"
                not in functions["retry_account_deletion_item"]
        ):
            raise MigrationBlocked("0067 cleanup hold/claim postflight differs")

        unaudited_counts = []
        for role, query in (
            (
                "vervfy_storage_lifecycle_owner",
                """
                    SELECT count(*)
                      FROM vervfy_storage.cleanup_jobs
                     WHERE state IN ('held','manual_review')
                       AND error_code IS NULL
                       AND exhaustion_reason IS NULL
                """,
            ),
            (
                "vervfy_b2_deletion_owner",
                """
                    SELECT count(*)
                      FROM vervfy_b2.account_deletion_items
                     WHERE status='held' AND failure_code IS NULL
                """,
            ),
        ):
            connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
            unaudited_counts.append(connection.execute(text(query)).scalar_one())
            connection.exec_driver_sql("RESET ROLE")
        unaudited_storage_holds, unaudited_b2_holds = unaudited_counts
        if unaudited_storage_holds or unaudited_b2_holds:
            raise MigrationBlocked(
                "0067 postflight found held queue records without an audit reason"
            )


def _verify_account_deletion_postflight(connection: Connection) -> None:
    """Confirm 0058 installed the Supabase allowlist and kept both gates closed."""
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [ACCOUNT_DELETION_TARGET_REVISION]:
        raise MigrationBlocked("Account-deletion migration postflight revision differs")

    connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    cleanup_gate = connection.execute(text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one_or_none()
    principal = connection.execute(text("""
        SELECT c.relrowsecurity,c.relforcerowsecurity,
               pg_catalog.pg_get_userbyid(c.relowner),
               (SELECT count(*) FROM vervfy_storage.cleanup_principals)
        FROM pg_catalog.pg_class c
        WHERE c.oid='vervfy_storage.cleanup_principals'::regclass
    """)).one_or_none()
    connection.exec_driver_sql("RESET ROLE")

    connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
    b2_gate = connection.execute(text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one_or_none()
    connection.exec_driver_sql("RESET ROLE")

    if (cleanup_gate, b2_gate) != (False, False):
        raise MigrationBlocked("Account-deletion postflight found an enabled physical cleanup gate")
    if principal is None or tuple(principal) != (
        True, True, "vervfy_storage_lifecycle_owner", 0
    ):
        raise MigrationBlocked("Cleanup principal allowlist is not empty and owner-protected")

    hook = connection.execute(text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,
               pg_catalog.has_function_privilege(
                   'supabase_auth_admin',
                   'public.vervfy_storage_cleanup_access_token_hook(jsonb)','EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   'authenticated',
                   'public.vervfy_storage_cleanup_access_token_hook(jsonb)','EXECUTE'
               ),
               pg_catalog.has_schema_privilege(
                   'supabase_auth_admin','public','USAGE'
               )
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'public.vervfy_storage_cleanup_access_token_hook(jsonb)'
        )
    """)).one_or_none()
    if hook is None or tuple(hook) != (
        "vervfy_storage_lifecycle_owner", True, True, False, True
    ):
        raise MigrationBlocked("Supabase cleanup-token hook postflight differs")

    helper = connection.execute(text("""
        SELECT pg_catalog.pg_get_functiondef(p.oid)
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'public.vervfy_storage_cleanup_object_delete_allowed(text,text)'
        )
    """)).scalar_one_or_none()
    if (
        helper is None
        or "supabase_storage_admin" not in helper
        or "authenticator" in helper
    ):
        raise MigrationBlocked(
            "Storage cleanup helper does not verify the Storage API connection identity"
        )


def _verify_upload_job_worker_access_postflight(connection: Connection) -> None:
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [UPLOAD_WORKER_ACCESS_TARGET_REVISION]:
        raise MigrationBlocked(
            "Upload worker privilege postflight revision is not exact"
        )
    _check_upload_job_processing_privileges(connection, worker_execute=False)
    try:
        connection.exec_driver_sql(
            "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
        )
        try:
            verify_upload_job_writer_gate(connection, maintenance_active=True)
        finally:
            connection.exec_driver_sql("RESET ROLE")
    except RuntimeError as exc:
        raise MigrationBlocked(str(exc)) from exc


def _disable_upload_job_maintenance_gate(connection: Connection) -> None:
    connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    connection.execute(
        text("SELECT vervfy_storage.set_upload_jobs_maintenance(false)")
    )
    connection.exec_driver_sql("RESET ROLE")


def _recover_committed_upload_job_migration(connection: Connection) -> None:
    _acquire_upload_job_writer_gate(connection)
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [UPLOAD_WORKER_ACCESS_TARGET_REVISION]:
        raise MigrationBlocked("Only a committed 0053 gate can be recovered")
    _check_upload_queue_roles(connection)
    _verify_upload_job_worker_access_postflight(connection)
    _disable_upload_job_maintenance_gate(connection)

    from scripts import storage_production_migration

    storage_production_migration._check_storage_acl_inventory(
        connection,
        owner="vervfy_storage_lifecycle_owner",
        executor="vervfy_storage_cleanup",
        worker="storage_cleanup_worker",
    )
    connection.commit()
    unlocked = connection.execute(
        text("SELECT pg_catalog.pg_advisory_unlock(:lock_id)"),
        {"lock_id": UPLOAD_JOB_WRITER_LOCK_ID},
    ).scalar_one()
    connection.commit()
    if not unlocked:
        raise MigrationBlocked("Unable to release recovered upload-job writer gate")


def _check_cover_cache_reader_acl(
    connection: Connection, migration_role: str
) -> None:
    facts = connection.execute(
        text("""
            SELECT pg_catalog.pg_get_userbyid(namespace.nspowner) AS schema_owner,
                   function.oid IS NOT NULL AS function_exists,
                   pg_catalog.pg_get_userbyid(function.proowner) AS function_owner,
                   function.prosecdef AS security_definer,
                   function.provolatile = 's' AS stable,
                   function.proconfig,
                   pg_catalog.has_schema_privilege(
                       'app_runtime',namespace.oid,'USAGE'
                   ) AS runtime_schema_usage,
                   pg_catalog.has_schema_privilege(
                       'app_runtime',namespace.oid,'CREATE'
                   ) AS runtime_schema_create,
                   pg_catalog.has_schema_privilege(
                       'vervfy_rls_data_owner',namespace.oid,'CREATE'
                   ) AS owner_schema_create,
                   pg_catalog.has_function_privilege(
                       'app_runtime',function.oid,'EXECUTE'
                   ) AS runtime_execute,
                   pg_catalog.has_table_privilege(
                       'vervfy_rls_data_owner','public.track_cover_cache','SELECT'
                   ) AS owner_cache_select,
                   pg_catalog.has_table_privilege(
                       'app_runtime','public.track_cover_cache','SELECT'
                   ) AS runtime_cache_select,
                   pg_catalog.has_table_privilege(
                       'app_runtime','public.track_cover_cache','INSERT'
                   ) AS runtime_cache_insert,
                   pg_catalog.has_table_privilege(
                       'app_runtime','public.track_cover_cache','UPDATE'
                   ) AS runtime_cache_update,
                   pg_catalog.has_table_privilege(
                       'app_runtime','public.track_cover_cache','DELETE'
                   ) AS runtime_cache_delete,
                   (
                       pg_catalog.has_table_privilege(
                           'anon','public.track_cover_cache','SELECT'
                       )
                       OR pg_catalog.has_table_privilege(
                           'anon','public.track_cover_cache','INSERT'
                       )
                       OR pg_catalog.has_table_privilege(
                           'anon','public.track_cover_cache','UPDATE'
                       )
                       OR pg_catalog.has_table_privilege(
                           'anon','public.track_cover_cache','DELETE'
                       )
                       OR pg_catalog.has_table_privilege(
                           'authenticated','public.track_cover_cache','SELECT'
                       )
                       OR pg_catalog.has_table_privilege(
                           'authenticated','public.track_cover_cache','INSERT'
                       )
                       OR pg_catalog.has_table_privilege(
                           'authenticated','public.track_cover_cache','UPDATE'
                       )
                       OR pg_catalog.has_table_privilege(
                           'authenticated','public.track_cover_cache','DELETE'
                       )
                       OR pg_catalog.has_table_privilege(
                           'service_role','public.track_cover_cache','SELECT'
                       )
                       OR pg_catalog.has_table_privilege(
                           'service_role','public.track_cover_cache','INSERT'
                       )
                       OR pg_catalog.has_table_privilege(
                           'service_role','public.track_cover_cache','UPDATE'
                       )
                       OR pg_catalog.has_table_privilege(
                           'service_role','public.track_cover_cache','DELETE'
                       )
                   ) AS exposed_cache_access,
                   pg_catalog.has_schema_privilege(
                       'anon',namespace.oid,'USAGE'
                   ) AS anon_schema_usage,
                   pg_catalog.has_schema_privilege(
                       'authenticated',namespace.oid,'USAGE'
                   ) AS authenticated_schema_usage,
                   pg_catalog.has_schema_privilege(
                       'service_role',namespace.oid,'USAGE'
                   ) AS service_schema_usage,
                   pg_catalog.has_function_privilege(
                       'anon',function.oid,'EXECUTE'
                   ) AS anon_execute,
                   pg_catalog.has_function_privilege(
                       'authenticated',function.oid,'EXECUTE'
                   ) AS authenticated_execute,
                   pg_catalog.has_function_privilege(
                       'service_role',function.oid,'EXECUTE'
                   ) AS service_execute,
                   COALESCE((
                       SELECT bool_or(acl.grantee=0
                                      AND acl.privilege_type='USAGE')
                       FROM pg_catalog.aclexplode(
                           COALESCE(
                               namespace.nspacl,
                               pg_catalog.acldefault('n'::"char",
                                                     namespace.nspowner)
                           )
                       ) AS acl
                   ),false) AS public_schema_usage,
                   COALESCE((
                       SELECT bool_or(acl.grantee=0
                                      AND acl.privilege_type='EXECUTE')
                       FROM pg_catalog.aclexplode(
                           COALESCE(
                               function.proacl,
                               pg_catalog.acldefault('f'::"char",
                                                     function.proowner)
                           )
                       ) AS acl
                   ),false) AS public_execute,
                   COALESCE((
                       SELECT bool_or(acl.grantee=0
                                      AND acl.privilege_type IN (
                                          'SELECT','INSERT','UPDATE','DELETE'
                                      ))
                       FROM pg_catalog.pg_class AS cache_table
                       CROSS JOIN LATERAL pg_catalog.aclexplode(
                           COALESCE(
                               cache_table.relacl,
                               pg_catalog.acldefault('r'::"char",
                                                     cache_table.relowner)
                           )
                       ) AS acl
                       WHERE cache_table.oid=
                           'public.track_cover_cache'::pg_catalog.regclass
                   ),false) AS public_cache_access
            FROM pg_catalog.pg_namespace AS namespace
            LEFT JOIN pg_catalog.pg_proc AS function
              ON function.oid=pg_catalog.to_regprocedure(
                  'vervfy_cover_cache.track_covers_for_keys(text[])'
              )
            WHERE namespace.nspname='vervfy_cover_cache'
        """)
    ).one_or_none()
    if facts is None:
        raise MigrationBlocked("0048 cover-cache schema is missing")

    checks = {
        "schema owner": facts.schema_owner == migration_role,
        "function exists": facts.function_exists,
        "function owner": facts.function_owner == "vervfy_rls_data_owner",
        "SECURITY DEFINER": facts.security_definer,
        "STABLE function": facts.stable,
        "pinned search_path": tuple(facts.proconfig or ())
        == ("search_path=pg_catalog, pg_temp",),
        "app_runtime schema USAGE": facts.runtime_schema_usage,
        "app_runtime schema CREATE": not facts.runtime_schema_create,
        "lifecycle owner schema CREATE": not facts.owner_schema_create,
        "app_runtime function EXECUTE": facts.runtime_execute,
        "owner cache SELECT": facts.owner_cache_select,
        "app_runtime direct cache access": not any(
            (
                facts.runtime_cache_select,
                facts.runtime_cache_insert,
                facts.runtime_cache_update,
                facts.runtime_cache_delete,
            )
        ),
        "exposed-role direct cache access": not facts.exposed_cache_access,
        "PUBLIC schema USAGE": not facts.public_schema_usage,
        "PUBLIC function EXECUTE": not facts.public_execute,
        "PUBLIC direct cache access": not facts.public_cache_access,
        "anon schema/function access": not (
            facts.anon_schema_usage or facts.anon_execute
        ),
        "authenticated schema/function access": not (
            facts.authenticated_schema_usage or facts.authenticated_execute
        ),
        "service_role schema/function access": not (
            facts.service_schema_usage or facts.service_execute
        ),
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise MigrationBlocked(
            "0048 cover-cache ACL verification failed: " + ", ".join(failed)
        )


def _upload_job_inventory(connection: Connection) -> dict[str, int]:
    row = connection.execute(
        text("""
            SELECT COALESCE(sum(job_counts.total),0) AS total,
                   COALESCE(sum(job_counts.recoverable_pending),0)
                       AS recoverable_pending,
                   COALESCE(sum(job_counts.recoverable_processing),0)
                       AS recoverable_processing,
                   COALESCE(sum(job_counts.upload_at_limit),0) AS upload_at_limit,
                   COALESCE(sum(job_counts.recoverable_artwork),0)
                       AS recoverable_artwork,
                   pg_catalog.pg_total_relation_size(
                       'public.upload_jobs'::regclass
                   ) AS table_bytes
            FROM public.users AS tenant
            CROSS JOIN LATERAL (
                SELECT pg_catalog.set_config(
                    'app.current_user_id',tenant.id::text,true
                ) AS user_id
            ) AS tenant_context
            CROSS JOIN LATERAL (
                SELECT count(*) AS total,
                       count(*) FILTER (
                           WHERE job.status='pending' AND job.attempts<3
                       ) AS recoverable_pending,
                       count(*) FILTER (
                           WHERE job.status='processing' AND job.attempts<3
                       ) AS recoverable_processing,
                       count(*) FILTER (
                           WHERE job.status IN ('pending','processing')
                             AND job.attempts>=3
                       ) AS upload_at_limit,
                       count(*) FILTER (
                           WHERE job.status='completed' AND job.cover_data IS NOT NULL
                       ) AS recoverable_artwork
                FROM public.upload_jobs AS job
                WHERE job.user_id=tenant_context.user_id
            ) AS job_counts
        """)
    ).mappings().one()
    return {name: int(row[name]) for name in row}


def _check_upload_writers_drained(connection: Connection) -> None:
    sessions = connection.execute(
        text("""
            SELECT DISTINCT activity.usename
            FROM pg_catalog.pg_stat_activity AS activity
            WHERE activity.datname=current_database()
              AND activity.pid<>pg_backend_pid()
              AND NOT (
                  activity.usename = 'postgres'
                  AND activity.application_name = 'pg_net 0.20.4'
                  AND activity.backend_type = 'pg_net 0.20.4 worker'
              )
              AND (
                  activity.usename='storage_cleanup_worker'
                  OR activity.usename='app_runtime'
                  OR EXISTS (
                      SELECT 1
                      FROM pg_catalog.pg_roles AS login
                      WHERE login.rolname=activity.usename
                        AND NOT login.rolsuper
                        AND (
                            pg_catalog.has_table_privilege(
                                login.rolname,'public.upload_jobs',
                                'INSERT,UPDATE,DELETE'
                            )
                            OR pg_catalog.has_any_column_privilege(
                                login.rolname,'public.upload_jobs','INSERT,UPDATE'
                            )
                        )
                  )
              )
            ORDER BY activity.usename
        """)
    ).scalars().all()
    if sessions:
        raise MigrationBlocked(
            "Upload writers or worker database sessions are not drained: "
            + ", ".join(sorted({str(session) for session in sessions}))
        )


def _acquire_upload_job_writer_gate(connection: Connection) -> None:
    connection.execute(
        text("SELECT pg_catalog.pg_advisory_lock(:lock_id)"),
        {"lock_id": UPLOAD_JOB_WRITER_LOCK_ID},
    )
    connection.commit()
    connection.exec_driver_sql(
        "LOCK TABLE public.upload_jobs IN ACCESS EXCLUSIVE MODE"
    )


def _upload_queue_security_snapshot(connection: Connection) -> tuple:
    table = connection.execute(
        text("""
            SELECT pg_catalog.pg_get_userbyid(relation.relowner),
                   relation.relrowsecurity,relation.relforcerowsecurity
            FROM pg_catalog.pg_class AS relation
            WHERE relation.oid='public.upload_jobs'::regclass
        """)
    ).one_or_none()
    if table is None or not table[1] or not table[2]:
        raise MigrationBlocked("upload_jobs must retain ENABLE/FORCE RLS")
    policies = connection.execute(
        text("""
            SELECT policy.polname,policy.polcmd,policy.polpermissive,
                   policy.polroles::text,
                   pg_catalog.pg_get_expr(policy.polqual,policy.polrelid),
                   pg_catalog.pg_get_expr(policy.polwithcheck,policy.polrelid)
            FROM pg_catalog.pg_policy AS policy
            WHERE policy.polrelid='public.upload_jobs'::regclass
            ORDER BY policy.polname
        """)
    ).all()
    if not any(row.polname == "upload_jobs_tenant_isolation" for row in policies):
        raise MigrationBlocked("upload_jobs tenant isolation policy is missing")
    return tuple(table), tuple(tuple(row) for row in policies)


def _verify_upload_queue_postflight(
    connection: Connection,
    expected_security: tuple,
    expected_inventory: Mapping[str, int],
) -> None:
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [UPLOAD_QUEUE_TARGET_REVISION]:
        raise MigrationBlocked("Upload-queue postflight revision is not exact")

    security = _upload_queue_security_snapshot(connection)
    if security[0] != expected_security[0]:
        raise MigrationBlocked("0049 changed upload_jobs ownership or RLS state")
    preexisting_policies = expected_security[1]
    current_policies = security[1]
    reconciliation_policies = {
        row[0]: row
        for row in current_policies
        if row[0] in {
            "upload_jobs_reconciliation",
            "upload_jobs_reconciliation_select",
        }
    }
    retained_policies = [
        row for row in current_policies
        if row[0] not in {
            "upload_jobs_reconciliation",
            "upload_jobs_reconciliation_select",
        }
    ]
    if (
        retained_policies != list(preexisting_policies)
        or set(reconciliation_policies) != {
            "upload_jobs_reconciliation",
            "upload_jobs_reconciliation_select",
        }
    ):
        raise MigrationBlocked(
            "0049 changed existing upload_jobs policies or omitted its owner policies"
        )

    owner_oid = connection.execute(
        text("SELECT 'vervfy_storage_lifecycle_owner'::regrole::oid")
    ).scalar_one()
    expected_roles = "{" + str(owner_oid) + "}"

    update_policy = reconciliation_policies["upload_jobs_reconciliation"]
    select_policy = reconciliation_policies[
        "upload_jobs_reconciliation_select"
    ]

    if (
        update_policy[1] != "w"
        or not update_policy[2]
        or update_policy[3] != expected_roles
        or update_policy[4] != "true"
        or update_policy[5] != "true"
        or select_policy[1] != "r"
        or not select_policy[2]
        or select_policy[3] != expected_roles
        or select_policy[4] != "true"
        or select_policy[5] is not None
    ):
        raise MigrationBlocked(
            "0049 reconciliation policies are broader than expected"
        )

    missing_owner_grants = connection.execute(
        text("""
            SELECT required.column_name,required.privilege
            FROM (
                SELECT selected.column_name,'SELECT'::text AS privilege
                FROM unnest(CAST(:select_columns AS text[]))
                     AS selected(column_name)
                UNION ALL
                SELECT updated.column_name,'UPDATE'::text AS privilege
                FROM unnest(CAST(:update_columns AS text[]))
                     AS updated(column_name)
            ) AS required
            WHERE NOT pg_catalog.has_column_privilege(
                'vervfy_storage_lifecycle_owner',
                'public.upload_jobs',
                required.column_name,
                required.privilege
            )
        """),
        {
            "select_columns": [
                "id",
                "user_id",
                "status",
                "attempts",
                "cover_data",
                "processing_token",
                "queue_lease_token",
                "queue_lease_expires_at",
                "queue_attempts",
                "artwork_attempts",
                "created_at",
                "error",
            ],
            "update_columns": [
                "status",
                "attempts",
                "error",
                "processing_token",
                "queue_lease_token",
                "queue_lease_expires_at",
                "queue_attempts",
                "artwork_attempts",
            ],
        },
    ).all()
    if missing_owner_grants:
        raise MigrationBlocked(
            "0049 lifecycle-owner upload_jobs column grants are incomplete"
        )

    columns = connection.execute(
        text("""
            SELECT attribute.attname,pg_catalog.format_type(
                       attribute.atttypid,attribute.atttypmod
                   ),attribute.attnotnull,
                   pg_catalog.pg_get_expr(default_value.adbin,
                                           default_value.adrelid)
            FROM pg_catalog.pg_attribute AS attribute
            LEFT JOIN pg_catalog.pg_attrdef AS default_value
              ON default_value.adrelid=attribute.attrelid
             AND default_value.adnum=attribute.attnum
            WHERE attribute.attrelid='public.upload_jobs'::regclass
              AND attribute.attname IN (
                  'queue_lease_token','queue_lease_expires_at',
                  'queue_attempts','artwork_attempts'
              )
              AND attribute.attnum>0 AND NOT attribute.attisdropped
            ORDER BY attribute.attname
        """)
    ).all()
    expected_columns = {
        ("artwork_attempts", "integer", True, "0"),
        ("queue_attempts", "integer", True, "0"),
        ("queue_lease_expires_at", "double precision", False, None),
        ("queue_lease_token", "uuid", False, None),
    }
    if {tuple(row) for row in columns} != expected_columns:
        raise MigrationBlocked("0049 upload_jobs columns/defaults are incomplete")

    constraints = connection.execute(
        text("""
            SELECT conname
            FROM pg_catalog.pg_constraint
            WHERE conrelid='public.upload_jobs'::regclass
              AND conname IN (
                  'ck_upload_jobs_queue_lease_pair',
                  'ck_upload_jobs_queue_attempts',
                  'ck_upload_jobs_artwork_attempts'
              )
              AND convalidated
        """)
    ).scalars().all()
    if set(constraints) != {
        "ck_upload_jobs_queue_lease_pair",
        "ck_upload_jobs_queue_attempts",
        "ck_upload_jobs_artwork_attempts",
    }:
        raise MigrationBlocked("0049 upload_jobs constraints are incomplete")

    index = connection.execute(
        text("""
            SELECT index_class.indisvalid,index_class.indisready,
                   pg_catalog.pg_get_indexdef(index_class.indexrelid)
            FROM pg_catalog.pg_index AS index_class
            JOIN pg_catalog.pg_class AS index_relation
              ON index_relation.oid=index_class.indexrelid
            WHERE index_class.indrelid='public.upload_jobs'::regclass
              AND index_relation.relname='ix_upload_jobs_queue_recovery'
        """)
    ).one_or_none()
    if (
        index is None
        or not index.indisvalid
        or not index.indisready
        or not all(
            name in index[2]
            for name in (
                "status",
                "queue_lease_expires_at",
                "created_at",
                "id",
            )
        )
    ):
        raise MigrationBlocked("0049 recovery index is missing or invalid")

    functions = connection.execute(
        text("""
            SELECT requested.signature,p.oid IS NOT NULL AS exists,
                   pg_catalog.pg_get_userbyid(p.proowner) AS owner,
                   p.prosecdef AS security_definer,p.proconfig,
                   pg_catalog.has_function_privilege(
                       'storage_cleanup_worker',p.oid,'EXECUTE'
                   ) AS worker_execute,
                   pg_catalog.has_function_privilege(
                       'app_runtime',p.oid,'EXECUTE'
                   ) AS runtime_execute,
                   pg_catalog.has_function_privilege(
                       'anon',p.oid,'EXECUTE'
                   ) AS anon_execute,
                   pg_catalog.has_function_privilege(
                       'authenticated',p.oid,'EXECUTE'
                   ) AS authenticated_execute,
                   pg_catalog.has_function_privilege(
                       'service_role',p.oid,'EXECUTE'
                   ) AS service_execute,
                   COALESCE(bool_or(
                       acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   ),false) AS public_execute
            FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
            LEFT JOIN LATERAL pg_catalog.to_regprocedure(requested.signature)
              AS resolved(oid) ON true
            LEFT JOIN pg_catalog.pg_proc AS p ON p.oid=resolved.oid
            LEFT JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    p.proacl,pg_catalog.acldefault('f'::"char",p.proowner)
                )
            ) AS acl ON true
            GROUP BY requested.signature,p.oid
            ORDER BY requested.signature
        """),
        {"signatures": list(UPLOAD_QUEUE_FUNCTIONS)},
    ).mappings().all()
    if len(functions) != len(UPLOAD_QUEUE_FUNCTIONS) or any(
        not row["exists"]
        or row["owner"] != "vervfy_storage_lifecycle_owner"
        or not row["security_definer"]
        or tuple(row["proconfig"] or ()) != ("search_path=pg_catalog, pg_temp",)
        or not row["worker_execute"]
        or row["runtime_execute"]
        or row["anon_execute"]
        or row["authenticated_execute"]
        or row["service_execute"]
        or row["public_execute"]
        for row in functions
    ):
        raise MigrationBlocked("0049 upload-queue function grants are not exact")

    if connection.execute(
        text("""
            SELECT pg_catalog.has_schema_privilege(
                'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
            ) OR pg_catalog.has_table_privilege(
                'storage_cleanup_worker','public.upload_jobs',
                'SELECT,INSERT,UPDATE,DELETE'
            ) OR pg_catalog.has_any_column_privilege(
                'storage_cleanup_worker','public.upload_jobs','SELECT,INSERT,UPDATE'
            )
        """)
    ).scalar_one():
        raise MigrationBlocked(
            "0049 left temporary schema CREATE or direct worker table access"
        )

    inventory = _upload_job_inventory(connection)
    if any(
        inventory[name] != expected_inventory[name]
        for name in expected_inventory
        if name != "table_bytes"
    ):
        raise MigrationBlocked("0049 changed upload-job rows or retry inventory")


def _upload_recovery_security_snapshot(connection: Connection) -> tuple:
    rls = connection.execute(
        text("""
            SELECT n.nspname,c.relname,
                   pg_catalog.pg_get_userbyid(c.relowner),
                   c.relrowsecurity,c.relforcerowsecurity
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
            WHERE (n.nspname='public' AND c.relname='upload_jobs')
               OR (n.nspname='vervfy_storage' AND c.relname='objects')
            ORDER BY n.nspname,c.relname
        """)
    ).all()
    policies = connection.execute(
        text("""
            SELECT n.nspname,c.relname,p.polname,p.polcmd,p.polpermissive,
                   p.polroles::text,
                   pg_catalog.pg_get_expr(p.polqual,p.polrelid),
                   pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid)
            FROM pg_catalog.pg_policy AS p
            JOIN pg_catalog.pg_class AS c ON c.oid=p.polrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
            WHERE (n.nspname='public' AND c.relname='upload_jobs')
               OR (n.nspname='vervfy_storage' AND c.relname='objects')
            ORDER BY n.nspname,c.relname,p.polname
        """)
    ).all()
    if len(rls) != 2 or any(not row.relrowsecurity or not row.relforcerowsecurity for row in rls):
        raise MigrationBlocked(
            "Upload migration tables must retain enabled and forced RLS"
        )
    return tuple(tuple(row) for row in rls), tuple(tuple(row) for row in policies)


def _verify_upload_recovery_postflight(
    connection: Connection,
    expected_security: tuple,
    expected_data: tuple,
    target_revision: str = UPLOAD_RECOVERY_TARGET_REVISION,
) -> None:
    revision = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision != [target_revision]:
        raise MigrationBlocked("Upload recovery postflight revision is not exact")

    security = _upload_recovery_security_snapshot(connection)
    if security != expected_security:
        raise MigrationBlocked(
            "Upload recovery migration changed RLS, ownership, or tenant policies"
        )

    columns = connection.execute(
        text("""
            SELECT table_schema||'.'||table_name||'.'||column_name
            FROM information_schema.columns
            WHERE (table_schema='public' AND table_name='upload_jobs'
                   AND column_name='retry_not_before')
               OR (table_schema='vervfy_storage' AND table_name='objects'
                   AND column_name IN (
                       'expected_sha256','integrity_state','reconcile_lease_until'
                   ))
        """)
    ).scalars().all()
    if set(columns) != {
        "public.upload_jobs.retry_not_before",
        "vervfy_storage.objects.expected_sha256",
        "vervfy_storage.objects.integrity_state",
        "vervfy_storage.objects.reconcile_lease_until",
    }:
        raise MigrationBlocked("Upload recovery postflight columns are incomplete")

    constraints = connection.execute(
        text("""
            SELECT conname
            FROM pg_catalog.pg_constraint
            WHERE conname IN (
                'ck_upload_jobs_retry_not_before',
                'ck_storage_objects_expected_sha256',
                'ck_storage_objects_integrity_state'
            ) AND convalidated
        """)
    ).scalars().all()
    if set(constraints) != {
        "ck_upload_jobs_retry_not_before",
        "ck_storage_objects_expected_sha256",
        "ck_storage_objects_integrity_state",
    }:
        raise MigrationBlocked(
            "Upload recovery postflight constraints are missing or unvalidated"
        )

    indexes = connection.execute(
        text("""
            SELECT index_class.indisvalid,index_class.indisready,
                   pg_catalog.pg_get_indexdef(index_class.indexrelid),
                   idx.relname
            FROM pg_catalog.pg_index AS index_class
            JOIN pg_catalog.pg_class AS idx
              ON idx.oid=index_class.indexrelid
            JOIN pg_catalog.pg_class AS rel
              ON rel.oid=index_class.indrelid
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid=rel.relnamespace
            WHERE (namespace.nspname='public'
                   AND rel.relname='upload_jobs'
                   AND idx.relname='ix_upload_jobs_queue_recovery')
               OR (namespace.nspname='vervfy_storage'
                   AND rel.relname='objects'
                   AND idx.relname='ix_storage_objects_reconciliation')
        """)
    ).all()
    if (
        len(indexes) != 2
        or any(not row.indisvalid or not row.indisready for row in indexes)
        or not any(
            row[3] == "ix_upload_jobs_queue_recovery"
            and "retry_not_before" in row[2]
            for row in indexes
        )
        or not any(
            row[3] == "ix_storage_objects_reconciliation"
            and "expected_sha256" in row[2]
            for row in indexes
        )
    ):
        raise MigrationBlocked("Upload recovery postflight indexes are invalid")

    functions = connection.execute(
        text("""
            SELECT p.proname,pg_catalog.pg_get_userbyid(p.proowner),
                   p.prosecdef,p.proconfig,
                   pg_catalog.has_function_privilege(
                       'app_runtime',p.oid,'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'storage_cleanup_worker',p.oid,'EXECUTE'
                   ),
                   COALESCE(bool_or(
                       acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   ),false),
                   COALESCE(bool_or(acl.grantee IN (
                       'anon'::regrole,'authenticated'::regrole,
                       'service_role'::regrole
                   ) AND acl.privilege_type='EXECUTE'),false)
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid=p.pronamespace
            LEFT JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    p.proacl,pg_catalog.acldefault('f'::"char",p.proowner)
                )
            ) AS acl ON true
            WHERE n.nspname='vervfy_storage'
              AND p.proname IN (
                  'reserve_sized_upload_object',
                  'reuse_upload_reservation',
                  'bind_upload_digest',
                  'mark_upload_mismatch'
              )
            GROUP BY p.oid
        """)
    ).all()
    if len(functions) != 4 or any(
        row[1] != "vervfy_storage_lifecycle_owner"
        or not row[2]
        or tuple(row[3] or ()) != ("search_path=pg_catalog, pg_temp",)
        or not row[4]
        or row[5]
        or row[6]
        or row[7]
        for row in functions
    ):
        raise MigrationBlocked(
            "Upload reconciliation function ownership or grants changed"
        )

    claim = connection.execute(
        text("""
            SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,
                   pg_catalog.has_function_privilege(
                       'storage_cleanup_worker',p.oid,'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'app_runtime',p.oid,'EXECUTE'
                   ),
                   COALESCE(bool_or(
                       acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   ),false)
            FROM pg_catalog.pg_proc AS p
            LEFT JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    p.proacl,pg_catalog.acldefault('f'::"char",p.proowner)
                )
            ) AS acl ON true
            WHERE p.oid=
                'vervfy_storage.claim_upload_job(integer,integer)'::regprocedure
            GROUP BY p.oid
        """)
    ).one_or_none()
    if (
        claim is None
        or claim[0] != "vervfy_storage_lifecycle_owner"
        or not claim[1]
        or tuple(claim[2] or ()) != ("search_path=pg_catalog, pg_temp",)
        or not claim[3]
        or claim[4]
        or claim[5]
    ):
        raise MigrationBlocked("Fenced upload claim function ACL changed")

    data = connection.execute(
        text("""
            SELECT
                (SELECT count(*) FROM public.upload_jobs),
                (SELECT count(*) FROM vervfy_storage.objects),
                (SELECT count(*) FROM vervfy_storage.recording_claims),
                (SELECT coalesce(sum(reserved_bytes),0)
                 FROM vervfy_storage.objects)
        """)
    ).one()
    if tuple(data) != expected_data:
        raise MigrationBlocked(
            "Upload migration changed row counts or retained storage accounting"
        )

    if connection.execute(
        text("""
            SELECT pg_catalog.has_schema_privilege(
                'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
            ) OR pg_catalog.has_table_privilege(
                'storage_cleanup_worker','public.upload_jobs',
                'SELECT,INSERT,UPDATE,DELETE'
            ) OR pg_catalog.has_any_column_privilege(
                'storage_cleanup_worker','public.upload_jobs',
                'SELECT,INSERT,UPDATE'
            )
        """)
    ).scalar_one():
        raise MigrationBlocked(
            "Temporary schema creation or direct worker table access remains"
        )

    from scripts import storage_production_migration

    storage_production_migration._check_storage_acl_inventory(
        connection,
        owner="vervfy_storage_lifecycle_owner",
        executor="vervfy_storage_cleanup",
        worker="storage_cleanup_worker",
        writer_gate_active=target_revision == "0053_upload_job_worker",
    )


def _verify_b2_track_lookup_postflight(connection: Connection) -> None:
    row = connection.execute(text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner) AS owner,
               p.prosecdef AS security_definer,
               p.provolatile AS volatility,
               p.proconfig AS configuration,
               pg_catalog.pg_get_functiondef(p.oid) AS definition,
               pg_catalog.has_function_privilege(
                   'app_runtime',p.oid,'EXECUTE'
               ) AS runtime_execute,
               COALESCE(bool_or(
                   acl.grantee=0 AND acl.privilege_type='EXECUTE'
               ),false) AS public_execute
        FROM pg_catalog.pg_proc AS p
        LEFT JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
        ) AS acl ON true
        WHERE p.oid='vervfy_b2.get_track_object(text)'::regprocedure
        GROUP BY p.oid
    """)).one_or_none()
    if (
        row is None
        or row.owner != "vervfy_storage_lifecycle_owner"
        or not row.security_definer
        or row.volatility != "s"
        or tuple(row.configuration or ()) != ("search_path=pg_catalog, pg_temp",)
        or not row.runtime_execute
        or row.public_execute
        or "public.tracks" not in row.definition
        or "tr.user_id = actor" not in row.definition
    ):
        raise MigrationBlocked("0054 B2 track lookup security postflight failed")

    track_links = connection.execute(text("""
        SELECT c.relrowsecurity,c.relforcerowsecurity,
               pg_catalog.count(t.tgname) FILTER (
                   WHERE t.tgname IN (
                       'b2_track_link_immutable','b2_track_link_no_truncate'
                   ) AND t.tgenabled='O'
               ) AS append_only_guards,
               pg_catalog.has_schema_privilege(
                   'vervfy_storage_lifecycle_owner','vervfy_b2','CREATE'
               ) AS owner_create
        FROM pg_catalog.pg_class c
        LEFT JOIN pg_catalog.pg_trigger t
          ON t.tgrelid=c.oid AND NOT t.tgisinternal
        WHERE c.oid='vervfy_b2.track_objects'::regclass
        GROUP BY c.oid
    """)).one_or_none()
    if (
        track_links is None
        or not track_links.relrowsecurity
        or not track_links.relforcerowsecurity
        or track_links.append_only_guards != 2
        or track_links.owner_create
    ):
        raise MigrationBlocked("0054 changed retained B2 track mapping protections")


def preflight(
    connection: Connection,
    target: ProductionTarget,
    target_revision: str = TARGET_REVISION,
) -> dict[str, int] | None:
    if target_revision not in AUTHORIZATIONS:
        raise MigrationBlocked("Production migration target is not approved")
    _verify_client_tls(connection)
    with connection.begin():
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        connection.exec_driver_sql("SET LOCAL search_path TO public")
        identity = connection.execute(
            text("""
                SELECT current_database(), session_user, current_user,
                       current_schema(), current_setting('server_version_num')::integer
            """)
        ).one()
        db_name, session_user, current_user, schema, version_num = identity
        if db_name != target.database:
            raise MigrationBlocked(
                "Connected database does not match the approved target"
            )
        if session_user != target.username or current_user != target.username:
            raise MigrationBlocked(
                "Connected login does not match the approved migration role"
            )
        if schema != "public":
            raise MigrationBlocked("Production migration search path is not public")
        if version_num < 160000:
            raise MigrationBlocked(
                "PostgreSQL 16 or newer is required for membership checks"
            )

        principal = connection.execute(
            text("""
                SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole,
                       rolreplication, rolcanlogin
                FROM pg_catalog.pg_roles WHERE rolname = current_user
            """)
        ).one_or_none()
        if principal is None or any(principal[:5]) or not principal.rolcanlogin:
            raise MigrationBlocked(
                "Migration login must be unprivileged and able to log in"
            )

        privileges = connection.execute(
            text("""
                SELECT has_database_privilege(current_user, current_database(), 'CONNECT'),
                       has_database_privilege(current_user, current_database(), 'CREATE'),
                       has_schema_privilege(current_user, 'public', 'USAGE'),
                       has_schema_privilege(current_user, 'public', 'CREATE')
            """)
        ).one()
        if not all(privileges):
            raise MigrationBlocked(
                "Migration login requires database CONNECT/CREATE and public USAGE/CREATE"
            )

        owned = set(
            connection.execute(
                text("""
                    SELECT c.relname
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relkind IN ('r', 'p')
                      AND pg_catalog.pg_get_userbyid(c.relowner) = current_user
                """)
            ).scalars()
        )
        missing_ownership = sorted(set(REQUIRED_TABLES) - owned)
        if missing_ownership:
            raise MigrationBlocked(
                "Migration login must own required application tables: "
                + ", ".join(missing_ownership)
            )
        version_owner = connection.execute(
            text("""
                SELECT pg_catalog.pg_get_userbyid(c.relowner)
                FROM pg_catalog.pg_class c
                WHERE c.oid = 'public.alembic_version'::regclass
            """)
        ).scalar_one_or_none()
        if version_owner != current_user:
            raise MigrationBlocked("Migration login must own public.alembic_version")
        revision = (
            connection.execute(text("SELECT version_num FROM public.alembic_version"))
            .scalars()
            .all()
        )
        start_revision = {
            TARGET_REVISION: START_REVISION,
            FOLLOWUP_TARGET_REVISION: FOLLOWUP_START_REVISION,
            UPLOAD_QUEUE_TARGET_REVISION: UPLOAD_QUEUE_START_REVISION,
            UPLOAD_RECOVERY_TARGET_REVISION: UPLOAD_RECOVERY_START_REVISION,
            UPLOAD_ACCESS_TARGET_REVISION: UPLOAD_ACCESS_START_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION: UPLOAD_WORKER_ACCESS_START_REVISION,
            TRACK_LOOKUP_TARGET_REVISION: UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            LISTENING_DURATION_TARGET_REVISION: TRACK_LOOKUP_TARGET_REVISION,
            CLEANUP_GATE_TARGET_REVISION: LISTENING_DURATION_TARGET_REVISION,
            ACCOUNT_DELETION_OUTBOX_TARGET_REVISION: ACCOUNT_DELETION_START_REVISION,
            ACCOUNT_DELETION_TARGET_REVISION: ACCOUNT_DELETION_PERMISSIONS_START_REVISION,
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION: ACCOUNT_DELETION_CLAIMS_START_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION: ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION: ACCOUNT_DELETION_SCOPE_START_REVISION,
            **ACCOUNT_DELETION_FOLLOWUP_STARTS,
        }[target_revision]
        if revision != [start_revision]:
            raise MigrationBlocked(
                f"Expected exactly {start_revision}; found Alembic revision state {revision}"
            )
        existing_private_schema = connection.execute(
            text("""
                SELECT pg_catalog.to_regnamespace('vervfy_rls') IS NOT NULL
            """)
        ).scalar_one()
        if target_revision == TARGET_REVISION and existing_private_schema:
            raise MigrationBlocked(
                "Schema vervfy_rls already exists before migration 0046"
            )
        if target_revision in (
            FOLLOWUP_TARGET_REVISION,
            UPLOAD_QUEUE_TARGET_REVISION,
            UPLOAD_RECOVERY_TARGET_REVISION,
            UPLOAD_ACCESS_TARGET_REVISION,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            TRACK_LOOKUP_TARGET_REVISION,
            LISTENING_DURATION_TARGET_REVISION,
            CLEANUP_GATE_TARGET_REVISION,
            ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
            ACCOUNT_DELETION_TARGET_REVISION,
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            *ACCOUNT_DELETION_FOLLOWUP_TARGETS,
        ):
            private_schema_owner = connection.execute(
                text("""
                    SELECT pg_catalog.pg_get_userbyid(n.nspowner)
                    FROM pg_catalog.pg_namespace AS n
                    WHERE n.nspname='vervfy_rls'
                """)
            ).scalar_one_or_none()
            if not existing_private_schema or private_schema_owner != current_user:
                raise MigrationBlocked(
                    "Migration 0047 requires the 0046 private schema owned by "
                    "the migration login"
                )
            _check_recording_guard_functions(connection)
            if target_revision in (
                UPLOAD_QUEUE_TARGET_REVISION,
                UPLOAD_RECOVERY_TARGET_REVISION,
                UPLOAD_ACCESS_TARGET_REVISION,
                UPLOAD_WORKER_ACCESS_TARGET_REVISION,
                TRACK_LOOKUP_TARGET_REVISION,
                LISTENING_DURATION_TARGET_REVISION,
                CLEANUP_GATE_TARGET_REVISION,
                ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
                ACCOUNT_DELETION_TARGET_REVISION,
            ):
                _check_upload_queue_roles(connection)
                _check_cover_cache_reader_acl(connection, current_user)
            if target_revision == UPLOAD_RECOVERY_TARGET_REVISION:
                _check_upload_recovery_preflight(connection)
            elif target_revision == UPLOAD_ACCESS_TARGET_REVISION:
                _check_upload_access_preflight(connection)
            elif target_revision == UPLOAD_WORKER_ACCESS_TARGET_REVISION:
                _check_upload_job_worker_access_preflight(connection)
        if target_revision in (
            ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
            ACCOUNT_DELETION_TARGET_REVISION,
        ):
            _check_account_deletion_preflight(connection, target_revision)
        if target_revision in (
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            *ACCOUNT_DELETION_FOLLOWUP_TARGETS,
        ):
            _check_b2_deletion_claims_preflight(connection, target_revision)
        if target_revision in ACCOUNT_DELETION_FOLLOWUP_TARGETS:
            _check_account_deletion_followup_preflight(
                connection, target_revision
            )
        _check_role_graph(connection, current_user)
        if target_revision == UPLOAD_QUEUE_TARGET_REVISION:
            return _upload_job_inventory(connection)
    return None


def _engine(target: ProductionTarget):
    return create_engine(target.url, poolclass=NullPool, pool_pre_ping=True)


def run_check(
    target: ProductionTarget,
    target_revision: str = TARGET_REVISION,
    *,
    check_writers_drained: bool = False,
) -> dict[str, int] | None:
    engine = _engine(target)
    try:
        with engine.connect() as connection:
            inventory = preflight(connection, target, target_revision)
            if check_writers_drained:
                if target_revision not in WRITER_DRAIN_TARGETS:
                    raise MigrationBlocked(
                        "Writer-drain checks are only available for upload migrations"
                    )
                with connection.begin():
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    _check_upload_writers_drained(connection)
            return inventory
    finally:
        engine.dispose()


def run_upgrade(
    target: ProductionTarget,
    expires_at: str,
    target_revision: str = TARGET_REVISION,
    *,
    writers_stopped: bool = False,
) -> None:
    if target_revision not in AUTHORIZATIONS:
        raise MigrationBlocked("Production migration target is not approved")
    if target_revision in WRITER_DRAIN_TARGETS and not writers_stopped:
        raise MigrationBlocked(
            "Explicit confirmation that upload writers are stopped and worker "
            "processes are stopped is required"
        )
    if (
        target.connection_mode != "direct"
        or target.username != PRODUCTION_MIGRATION_ROLE
        or target.url.username != PRODUCTION_MIGRATION_ROLE
    ):
        raise MigrationBlocked(
            "Production upgrades require the direct vervfy_prod_migrator login"
        )
    expected_security = None
    expected_data = None
    expected_queue_security = None
    expected_queue_inventory = None
    engine = _engine(target)
    try:
        with engine.connect() as connection:
            connection.execute(
                text("SELECT pg_catalog.pg_advisory_lock(:lock_id)"),
                {"lock_id": MIGRATION_LOCK_ID},
            )
            connection.commit()
            if target_revision == UPLOAD_WORKER_ACCESS_TARGET_REVISION:
                current_revision = connection.execute(
                    text("SELECT version_num FROM public.alembic_version")
                ).scalars().all()
                connection.commit()
                if current_revision == [UPLOAD_WORKER_ACCESS_TARGET_REVISION]:
                    maintenance_active = connection.execute(
                        text("""
                            SELECT active
                            FROM vervfy_storage.upload_jobs_maintenance_gate
                            WHERE singleton
                        """)
                    ).scalar_one_or_none()
                    connection.commit()
                    if maintenance_active is not True:
                        raise MigrationBlocked(
                            "0053 is already installed and its maintenance gate is inactive"
                        )
                    _recover_committed_upload_job_migration(connection)
                    return
            preflight(connection, target, target_revision)
            writer_gate_active = (
                target_revision == UPLOAD_WORKER_ACCESS_TARGET_REVISION
            )
            if writer_gate_active:
                _acquire_upload_job_writer_gate(connection)
                _check_upload_job_worker_access_preflight(connection)
            if target_revision in (
                UPLOAD_QUEUE_TARGET_REVISION,
                UPLOAD_RECOVERY_TARGET_REVISION,
                UPLOAD_ACCESS_TARGET_REVISION,
                UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            ):
                if writer_gate_active:
                    _check_upload_writers_drained(connection)
                    if target_revision == UPLOAD_QUEUE_TARGET_REVISION:
                        expected_queue_security = _upload_queue_security_snapshot(
                            connection
                        )
                        expected_queue_inventory = _upload_job_inventory(connection)
                    else:
                        expected_security = _upload_recovery_security_snapshot(
                            connection
                        )
                        expected_data = connection.execute(
                            text("""
                                SELECT
                                    (SELECT count(*) FROM public.upload_jobs),
                                    (SELECT count(*) FROM vervfy_storage.objects),
                                    (SELECT count(*) FROM vervfy_storage.recording_claims),
                                    (SELECT coalesce(sum(reserved_bytes),0)
                                     FROM vervfy_storage.objects)
                            """)
                        ).one()
                        expected_data = tuple(expected_data)
                else:
                    with connection.begin():
                        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                        _check_upload_writers_drained(connection)
                        if target_revision == UPLOAD_QUEUE_TARGET_REVISION:
                            expected_queue_security = _upload_queue_security_snapshot(
                                connection
                            )
                            expected_queue_inventory = _upload_job_inventory(connection)
                        else:
                            expected_security = _upload_recovery_security_snapshot(
                                connection
                            )
                            expected_data = connection.execute(
                                text("""
                                    SELECT
                                        (SELECT count(*) FROM public.upload_jobs),
                                        (SELECT count(*) FROM vervfy_storage.objects),
                                        (SELECT count(*) FROM vervfy_storage.recording_claims),
                                        (SELECT coalesce(sum(reserved_bytes),0)
                                         FROM vervfy_storage.objects)
                                """)
                            ).one()
                            expected_data = tuple(expected_data)
            connection.exec_driver_sql("SET search_path TO public")
            if not writer_gate_active:
                connection.commit()
            validate_authorization(expires_at)

            os.environ["DATABASE_URL"] = target.url.render_as_string(
                hide_password=False
            )
            os.environ["MIGRATION_DATABASE_URL"] = target.url.render_as_string(
                hide_password=False
            )
            from alembic.config import Config

            from alembic import command

            config = Config(str(ROOT / "alembic.ini"))
            config.attributes["vervfy_production_migration_runner"] = True
            config.attributes["connection"] = connection
            validate_authorization(expires_at)
            validate_migration_chain(target_revision)
            command.upgrade(config, target_revision)

            with (
                nullcontext()
                if writer_gate_active
                else connection.begin()
            ):
                final_revision = (
                    connection.execute(
                        text("SELECT version_num FROM public.alembic_version")
                    )
                    .scalars()
                    .all()
                )
                if final_revision != [target_revision]:
                    raise MigrationBlocked(
                        "Alembic completed without recording the exact target revision"
                    )
                if target_revision == UPLOAD_QUEUE_TARGET_REVISION:
                    if (
                        expected_queue_security is None
                        or expected_queue_inventory is None
                    ):
                        raise MigrationBlocked(
                            "Upload-queue pre-migration snapshot is missing"
                        )
                    _verify_upload_queue_postflight(
                        connection,
                        expected_queue_security,
                        expected_queue_inventory,
                    )
                elif target_revision == UPLOAD_RECOVERY_TARGET_REVISION:
                    _verify_upload_recovery_postflight(
                        connection, expected_security, expected_data
                    )
                elif target_revision == UPLOAD_ACCESS_TARGET_REVISION:
                    _verify_upload_recovery_postflight(
                        connection,
                        expected_security,
                        expected_data,
                        target_revision=UPLOAD_ACCESS_TARGET_REVISION,
                    )
                elif target_revision == UPLOAD_WORKER_ACCESS_TARGET_REVISION:
                    _verify_upload_recovery_postflight(
                        connection,
                        expected_security,
                        expected_data,
                        target_revision=UPLOAD_WORKER_ACCESS_TARGET_REVISION,
                    )
                    _verify_upload_job_worker_access_postflight(connection)
                    _disable_upload_job_maintenance_gate(connection)
                    from scripts import storage_production_migration

                    storage_production_migration._check_storage_acl_inventory(
                        connection,
                        owner="vervfy_storage_lifecycle_owner",
                        executor="vervfy_storage_cleanup",
                        worker="storage_cleanup_worker",
                    )
                elif target_revision == TRACK_LOOKUP_TARGET_REVISION:
                    _verify_b2_track_lookup_postflight(connection)
                elif target_revision == ACCOUNT_DELETION_OUTBOX_TARGET_REVISION:
                    _verify_b2_account_deletion_outbox_postflight(connection)
                elif target_revision == ACCOUNT_DELETION_TARGET_REVISION:
                    _verify_account_deletion_postflight(connection)
                elif target_revision in (
                    ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
                    ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
                    ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
                    *ACCOUNT_DELETION_FOLLOWUP_TARGETS,
                ):
                    _verify_b2_deletion_claims_postflight(connection, target_revision)
                if target_revision in ACCOUNT_DELETION_FOLLOWUP_TARGETS:
                    _verify_account_deletion_followup_postflight(
                        connection, target_revision
                    )
            if writer_gate_active:
                connection.commit()
                unlocked = connection.execute(
                    text("SELECT pg_catalog.pg_advisory_unlock(:lock_id)"),
                    {"lock_id": UPLOAD_JOB_WRITER_LOCK_ID},
                ).scalar_one()
                connection.commit()
                if not unlocked:
                    raise MigrationBlocked(
                        "Upload-job writer gate was not held through postflight"
                    )
    finally:
        engine.dispose()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    for operation in ("check", "upgrade"):
        subparser = subparsers.add_parser(operation)
        subparser.add_argument("--confirm-project-ref", required=True)
        if operation == "upgrade":
            subparser.add_argument(
                "--authorize-production-migration",
                required=True,
                choices=AUTHORIZATIONS,
            )
            subparser.add_argument(
                "--authorization-expires-at",
                required=True,
                help="UTC RFC3339 expiry; must be within 15 minutes",
            )
            subparser.add_argument(
                "--confirm-all-writers-stopped",
                action="store_true",
                help="Confirm upload writers and worker processes are stopped",
            )
        else:
            subparser.add_argument(
                "--target-revision",
                choices=AUTHORIZATIONS,
                default=TARGET_REVISION,
                help="Approved migration target for the read-only preflight",
            )
            subparser.add_argument(
                "--check-writers-drained",
                action="store_true",
                help="Read-only check that upload writers and workers have no sessions",
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        target_revision = (
            args.authorize_production_migration
            if args.operation == "upgrade"
            else args.target_revision
        )
        validate_migration_chain(target_revision)
        target = load_target()
        if args.confirm_project_ref != target.project_ref:
            raise MigrationBlocked(
                "Confirmation does not match the configured production project"
            )
        if args.operation == "upgrade":
            validate_authorization(args.authorization_expires_at)
            run_upgrade(
                target,
                args.authorization_expires_at,
                target_revision,
                writers_stopped=args.confirm_all_writers_stopped,
            )
            print(f"Production migration completed at {target_revision}")
        else:
            check_writers_drained = getattr(args, "check_writers_drained", False)
            inventory = run_check(
                target,
                target_revision,
                check_writers_drained=check_writers_drained,
            )
            preflight_start = {
                TARGET_REVISION: START_REVISION,
                FOLLOWUP_TARGET_REVISION: FOLLOWUP_START_REVISION,
                UPLOAD_QUEUE_TARGET_REVISION: UPLOAD_QUEUE_START_REVISION,
                UPLOAD_RECOVERY_TARGET_REVISION: UPLOAD_RECOVERY_START_REVISION,
                UPLOAD_ACCESS_TARGET_REVISION: UPLOAD_ACCESS_START_REVISION,
                UPLOAD_WORKER_ACCESS_TARGET_REVISION: UPLOAD_WORKER_ACCESS_START_REVISION,
                TRACK_LOOKUP_TARGET_REVISION: UPLOAD_WORKER_ACCESS_TARGET_REVISION,
                LISTENING_DURATION_TARGET_REVISION: TRACK_LOOKUP_TARGET_REVISION,
                CLEANUP_GATE_TARGET_REVISION: LISTENING_DURATION_TARGET_REVISION,
                ACCOUNT_DELETION_OUTBOX_TARGET_REVISION: ACCOUNT_DELETION_START_REVISION,
                ACCOUNT_DELETION_TARGET_REVISION: ACCOUNT_DELETION_PERMISSIONS_START_REVISION,
                ACCOUNT_DELETION_CLAIMS_TARGET_REVISION: ACCOUNT_DELETION_CLAIMS_START_REVISION,
                ACCOUNT_DELETION_REPLAY_TARGET_REVISION: ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
                ACCOUNT_DELETION_SCOPE_TARGET_REVISION: ACCOUNT_DELETION_SCOPE_START_REVISION,
                **ACCOUNT_DELETION_FOLLOWUP_STARTS,
            }[target_revision]
            print(
                f"Read-only production preflight passed at "
                f"{preflight_start}; "
                "no migration was executed"
            )
            if inventory is not None:
                print(
                    "Upload-job inventory (attempt limit 3): "
                    f"total={inventory['total']} "
                    f"recoverable_pending={inventory['recoverable_pending']} "
                    f"recoverable_processing={inventory['recoverable_processing']} "
                    f"upload_at_limit={inventory['upload_at_limit']} "
                    f"recoverable_artwork={inventory['recoverable_artwork']} "
                    f"table_bytes={inventory['table_bytes']}"
                )
            if check_writers_drained:
                print("Upload writers and workers are drained")
        return 0
    except MigrationBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - top-level runner must fail closed on any error
        print(
            "FAILED: production migration stopped; "
            f"{type(exc).__name__}; details omitted to protect connection data",
            file=sys.stderr,
        )
        if isinstance(exc, RuntimeError) and str(exc).startswith(
            "0048 track-cover cache reader verification failed:"
        ):
            print(str(exc), file=sys.stderr)
        traceback.print_tb(exc.__traceback__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
