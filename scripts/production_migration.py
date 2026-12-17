#!/usr/bin/env python3
"""Fail-closed, explicitly authorized production Alembic upgrade runner."""
from __future__ import annotations

import argparse
import os
import re
import sys
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]
START_REVISION = "0045_recording_upload_recovery"
TARGET_REVISION = "0046_account_rls_remediation"
FOLLOWUP_START_REVISION = TARGET_REVISION
FOLLOWUP_TARGET_REVISION = "0048_track_cover_cache_reader"
AUTHORIZATIONS = (TARGET_REVISION, FOLLOWUP_TARGET_REVISION)
AUTHORIZATION = TARGET_REVISION
AUTHORIZATION_TTL = timedelta(minutes=15)
EXPECTED_MIGRATION_COUNTS = {
    TARGET_REVISION: 46,
    FOLLOWUP_TARGET_REVISION: 47,
}
STAGING_PROJECT_REF = "xgqvwqogdtktgfuubzwk"
PRODUCTION_PROJECT_REF = "llxmskxxchpmeavorusj"
PRODUCTION_MIGRATION_ROLE = "vervfy_prod_migrator"
SESSION_POOLER_HOST = "aws-0-us-east-2.pooler.supabase.com"
PROJECT_REF_PATTERN = re.compile(r"[a-z0-9]{20}\Z")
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
            raise MigrationBlocked(f"Unset {name}; use only VERVFY_PRODUCTION_DATABASE_URL")
    for name in FORBIDDEN_PG_ENV:
        if values.get(name, "").strip():
            raise MigrationBlocked(f"Unset {name}; libpq overrides are not allowed")

    pgsslrootcert = Path(_required(values, "PGSSLROOTCERT"))
    if not pgsslrootcert.is_absolute():
        raise MigrationBlocked("PGSSLROOTCERT must be an absolute readable CA bundle path")
    try:
        resolved_pgsslrootcert = pgsslrootcert.resolve(strict=True)
    except (OSError, RuntimeError):
        raise MigrationBlocked("PGSSLROOTCERT is unavailable") from None
    if (
        not resolved_pgsslrootcert.is_file()
        or not os.access(resolved_pgsslrootcert, os.R_OK)
    ):
        raise MigrationBlocked("PGSSLROOTCERT must be an absolute readable CA bundle path")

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
        raise MigrationBlocked("Expected production user must be the restricted migration role")

    raw_url = _required(values, "VERVFY_PRODUCTION_DATABASE_URL")
    try:
        url = make_url(raw_url)
    except Exception:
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
        raise MigrationBlocked("Authorization expiry must be UTC RFC3339 seconds ending in Z")
    try:
        expiry = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC
        )
    except ValueError:
        raise MigrationBlocked("Authorization expiry is not a valid UTC timestamp") from None
    current = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if expiry <= current or expiry > current + AUTHORIZATION_TTL:
        raise MigrationBlocked("Authorization must be active and expire within 15 minutes")


def validate_migration_chain(target_revision: str = TARGET_REVISION) -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    if target_revision not in AUTHORIZATIONS:
        raise MigrationBlocked("Production migration target is not approved")
    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    chain = list(script.walk_revisions())
    repository_head = chain[0].revision if chain else None
    expected_repository_heads = (
        (TARGET_REVISION, FOLLOWUP_TARGET_REVISION)
        if target_revision == TARGET_REVISION
        else (FOLLOWUP_TARGET_REVISION,)
    )
    expected_count = EXPECTED_MIGRATION_COUNTS.get(repository_head)
    if (
        script.get_heads() != [repository_head]
        or repository_head not in expected_repository_heads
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
        newer.down_revision != older.revision
        for newer, older in zip(chain, chain[1:])
    ):
        raise MigrationBlocked("Local Alembic history is not a single linear chain")
    target = script.get_revision(target_revision)
    expected_parent = (
        START_REVISION
        if target_revision == TARGET_REVISION
        else FOLLOWUP_START_REVISION
    )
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
    if login is None or not login.rolcanlogin or any(login[index] for index in range(2, 8)):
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
        settings = tuple(
            re.sub(r"\s+", "", value) for value in (row.proconfig or ())
        )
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


def preflight(
    connection: Connection,
    target: ProductionTarget,
    target_revision: str = TARGET_REVISION,
) -> None:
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
            raise MigrationBlocked("Connected database does not match the approved target")
        if session_user != target.username or current_user != target.username:
            raise MigrationBlocked("Connected login does not match the approved migration role")
        if schema != "public":
            raise MigrationBlocked("Production migration search path is not public")
        if version_num < 160000:
            raise MigrationBlocked("PostgreSQL 16 or newer is required for membership checks")

        principal = connection.execute(
            text("""
                SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole,
                       rolreplication, rolcanlogin
                FROM pg_catalog.pg_roles WHERE rolname = current_user
            """)
        ).one_or_none()
        if principal is None or any(principal[:5]) or not principal.rolcanlogin:
            raise MigrationBlocked("Migration login must be unprivileged and able to log in")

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
        revision = connection.execute(
            text("SELECT version_num FROM public.alembic_version")
        ).scalars().all()
        start_revision = (
            START_REVISION
            if target_revision == TARGET_REVISION
            else FOLLOWUP_START_REVISION
        )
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
        if target_revision == FOLLOWUP_TARGET_REVISION:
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
        _check_role_graph(connection, current_user)


def _engine(target: ProductionTarget):
    return create_engine(target.url, poolclass=NullPool, pool_pre_ping=True)


def run_check(
    target: ProductionTarget, target_revision: str = TARGET_REVISION
) -> None:
    engine = _engine(target)
    try:
        with engine.connect() as connection:
            preflight(connection, target, target_revision)
    finally:
        engine.dispose()


def run_upgrade(
    target: ProductionTarget,
    expires_at: str,
    target_revision: str = TARGET_REVISION,
) -> None:
    if target_revision not in AUTHORIZATIONS:
        raise MigrationBlocked("Production migration target is not approved")
    if (
        target.connection_mode != "direct"
        or target.username != PRODUCTION_MIGRATION_ROLE
        or target.url.username != PRODUCTION_MIGRATION_ROLE
    ):
        raise MigrationBlocked(
            "Production upgrades require the direct vervfy_prod_migrator login"
        )
    engine = _engine(target)
    try:
        with engine.connect() as connection:
            connection.execute(
                text("SELECT pg_catalog.pg_advisory_lock(:lock_id)"),
                {"lock_id": MIGRATION_LOCK_ID},
            )
            connection.commit()
            preflight(connection, target, target_revision)
            connection.exec_driver_sql("SET search_path TO public")
            connection.commit()
            validate_authorization(expires_at)

            os.environ["DATABASE_URL"] = target.url.render_as_string(hide_password=False)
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

            with connection.begin():
                final_revision = connection.execute(
                    text("SELECT version_num FROM public.alembic_version")
                ).scalars().all()
                if final_revision != [target_revision]:
                    raise MigrationBlocked(
                        "Alembic completed without recording the exact target revision"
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
        else:
            subparser.add_argument(
                "--target-revision",
                choices=AUTHORIZATIONS,
                default=TARGET_REVISION,
                help="Approved migration target for the read-only preflight",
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
            raise MigrationBlocked("Confirmation does not match the configured production project")
        if args.operation == "upgrade":
            validate_authorization(args.authorization_expires_at)
            run_upgrade(target, args.authorization_expires_at, target_revision)
            print(f"Production migration completed at {target_revision}")
        else:
            run_check(target, target_revision)
            print(
                f"Read-only production preflight passed at "
                f"{START_REVISION if target_revision == TARGET_REVISION else FOLLOWUP_START_REVISION}; "
                "no migration was executed"
            )
        return 0
    except MigrationBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
    except Exception as exc:
        print(
            "FAILED: production migration stopped; "
            f"{type(exc).__name__}; details omitted to protect connection data",
            file=sys.stderr,
        )
        traceback.print_tb(exc.__traceback__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
