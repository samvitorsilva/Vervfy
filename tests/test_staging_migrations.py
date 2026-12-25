"""Full-chain regressions in a disposable Unix-socket-only PostgreSQL cluster."""

import ast
import importlib.util
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.exc import DBAPIError

from alembic import command

ROOT = Path(__file__).resolve().parents[1]
HEAD = "0053_upload_job_worker"
CHAIN_HEAD = "0056_upload_maintenance_gate_rls"
POSTGRES_TEST_PORT = 55432
PRE_ACCOUNT_MIGRATION_HEAD = "0020_playlist_last_played"
ACCOUNT_TABLES = {
    "users",
    "tracks",
    "favorites",
    "playlists",
    "playlist_tracks",
    "upload_jobs",
    "artist_photos",
    "track_listens",
    "provider_identities",
}


def migration(filename):
    spec = importlib.util.spec_from_file_location(
        "reviewed_migration", ROOT / "alembic/versions" / filename
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MigrationChainTests(unittest.TestCase):
    def test_complete_linear_chain_includes_oauth_migrations(self):
        script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
        self.assertEqual(script.get_heads(), [CHAIN_HEAD])
        chain = list(script.walk_revisions())
        self.assertEqual(len(chain), 56)
        for newer, older in itertools.pairwise(chain):
            self.assertEqual(newer.down_revision, older.revision)
        self.assertIsNone(chain[-1].down_revision)
        self.assertTrue(
            {
                "0021_provider_identities",
                "0022_provider_identity_lookup",
                "0023_missing_media_columns",
                "0024_provider_identity_access",
                "0027_webauthn_foundation",
                "0028_webauthn_enrollment",
            }
            <= {r.revision for r in chain}
        )

    def test_alembic_environment_selector_is_normalized(self):
        env_path = ROOT / "alembic/env.py"
        tree = ast.parse(env_path.read_text())
        helper = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_environment_name"
        )
        module = ast.Module(body=[helper], type_ignores=[])
        namespace = {"os": os}
        exec(compile(module, str(env_path), "exec"), namespace)  # noqa: S102 - executes only the AST-isolated helper
        for value in ("staging", "Staging", " staging "):
            with self.subTest(value=value), patch.dict(
                os.environ, {"VERVFY_ENVIRONMENT": value}
            ):
                self.assertEqual(namespace["_environment_name"](), "staging")
        for value in ("production", "Production", " production "):
            with self.subTest(value=value), patch.dict(
                os.environ, {"VERVFY_ENVIRONMENT": value}
            ):
                self.assertEqual(namespace["_environment_name"](), "production")

        source = env_path.read_text()
        self.assertIn('if environment == "staging":', source)
        self.assertIn('if environment == "production" and (', source)
        self.assertNotIn('os.environ.get("VERVFY_ENVIRONMENT") == "staging"', source)

    def test_0046_preflight_precedes_first_mutation(self):
        tree = ast.parse(
            (ROOT / "alembic/versions/0046_account_rls_remediation.py").read_text()
        )
        upgrade = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        )
        calls = [
            statement.value.func.id
            for statement in upgrade.body
            if isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
        ]
        first_mutation = calls.index("_revoke_public_access")
        for check in (
            "_check_migration_ddl_authority",
            "_check_runtime_role",
            "_check_migration_role_memberships",
            "_check_owner_role",
            "_check_tables",
            "_check_lifecycle_owner_memberships",
            "_check_private_schema_absent",
            "_check_owner_function_defaults",
            "_check_public_schema_privileges",
            "_check_exposed_role_table_defaults",
        ):
            self.assertLess(calls.index(check), first_mutation, check)
        public_usage_check = next(
            node for node in ast.walk(upgrade)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_check_public_schema_privileges"
        )
        self.assertTrue(
            any(
                keyword.arg == "require_owner_usage"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in public_usage_check.keywords
            )
        )

        postflight = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_verify_after"
        )
        postflight_calls = {
            node.func.id for node in ast.walk(postflight)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertIn("_check_exposed_role_table_defaults", postflight_calls)
        self.assertIn("_check_migration_role_memberships", postflight_calls)

    def test_0046_table_default_acl_query_covers_access_paths(self):
        verifier = migration("0046_account_rls_remediation.py")
        bind = Mock()
        bind.execute.return_value.mappings.return_value.all.return_value = []

        verifier._check_exposed_role_table_defaults(bind)

        query = str(bind.execute.call_args.args[0])
        self.assertIn("d.defaclobjtype='r'", query)
        self.assertIn("d.defaclrole=current_user::regrole", query.replace(" ", ""))
        for schema in ("public", "storage", "graphql", "graphql_public"):
            self.assertIn(f"'{schema}'", query)
        self.assertIn("acl.grantee=0", query)
        for role in ("anon", "authenticated", "service_role"):
            self.assertIn(role, query)
        self.assertIn("acl.grantee=exposed.role_name::regrole", query)
        self.assertIn("exposed.role_name,acl.grantee,'USAGE'", query)
        self.assertIn("exposed.role_name,acl.grantee,'SET'", query)
        self.assertNotIn("supabase_admin", query)
        self.assertNotIn("postgres", query)
        self.assertNotIn("ALTER DEFAULT PRIVILEGES", query)

    def test_0046_table_default_acl_rejects_public_and_direct_service_role(self):
        verifier = migration("0046_account_rls_remediation.py")
        for grantee in ("PUBLIC", "anon", "authenticated", "service_role"):
            with self.subTest(grantee=grantee):
                bind = Mock()
                bind.execute.return_value.mappings.return_value.all.return_value = [
                    Mock(
                        owner="vervfy_prod_migrator",
                        schema_name="public",
                        grantee=grantee,
                        grantor="postgres",
                        privilege_type="SELECT",
                        grant_option=False,
                        exposed_role="anon",
                    )
                ]
                with self.assertRaisesRegex(
                    RuntimeError,
                    r"owner=vervfy_prod_migrator, schema=public, "
                    rf"grantee={grantee}, grantor=postgres, privilege=SELECT, "
                    r"grant_option=False",
                ):
                    verifier._check_service_role_table_defaults(bind)

    def test_0046_table_default_acl_rejects_inherited_and_set_roles(self):
        verifier = migration("0046_account_rls_remediation.py")
        for membership_path in ("USAGE", "SET"):
            with self.subTest(membership_path=membership_path):
                bind = Mock()
                bind.execute.return_value.mappings.return_value.all.return_value = [
                    Mock(
                        owner="vervfy_prod_migrator",
                        schema_name="public",
                        grantee="table_reader_group",
                        grantor="postgres",
                        privilege_type="SELECT",
                        grant_option=True,
                        exposed_role="authenticated",
                    )
                ]
                with self.assertRaisesRegex(
                    RuntimeError, "grantee=table_reader_group.*grant_option=True"
                ):
                    verifier._check_exposed_role_table_defaults(bind)
                query = str(bind.execute.call_args.args[0])
                self.assertIn(
                    f"exposed.role_name,acl.grantee,'{membership_path}'",
                    query,
                )

    def test_0046_table_default_acl_allows_unrelated_grants(self):
        verifier = migration("0046_account_rls_remediation.py")
        bind = Mock()
        bind.execute.return_value.mappings.return_value.all.return_value = []

        verifier._check_exposed_role_table_defaults(bind)

    def test_0046_migration_authority_fails_closed(self):
        verifier = migration("0046_account_rls_remediation.py")
        for authority in ((False, True), (True, False)):
            with self.subTest(authority=authority):
                bind = Mock()
                bind.execute.return_value.one.return_value = authority
                with self.assertRaisesRegex(RuntimeError, "Migration login requires"):
                    verifier._check_migration_ddl_authority(bind)

    def test_0046_migration_authority_does_not_require_public_grant_option(self):
        verifier = migration("0046_account_rls_remediation.py")
        bind = Mock()
        bind.execute.return_value.one.return_value = (True, True)

        verifier._check_migration_ddl_authority(bind)

        query = str(bind.execute.call_args.args[0])
        self.assertNotIn("is_grantable", query)
        self.assertNotIn("can_grant_public_usage", query)

    def test_sqlite_cover_constraint_preserves_rows(self):
        engine = sa.create_engine("sqlite://")
        try:
            with engine.begin() as c:
                c.exec_driver_sql(
                    "CREATE TABLE tracks (id TEXT PRIMARY KEY, cover_source VARCHAR(20) NOT NULL, CONSTRAINT ck_tracks_cover_source CHECK (cover_source IN ('embedded','user','placeholder','unknown')))"
                )
                c.exec_driver_sql("INSERT INTO tracks VALUES ('old','embedded')")
                with Operations.context(MigrationContext.configure(c)):
                    migration("0025_track_cover_sources.py").upgrade()
                    migration("0026_application_runtime_grants.py").upgrade()
                c.exec_driver_sql("INSERT INTO tracks VALUES ('new','generated')")
                self.assertEqual(
                    c.exec_driver_sql("SELECT cover_source FROM tracks ORDER BY id")
                    .scalars()
                    .all(),
                    ["generated", "embedded"],
                )
                with self.assertRaises(DBAPIError):
                    c.exec_driver_sql("INSERT INTO tracks VALUES ('bad','invalid')")
        finally:
            engine.dispose()

    def test_new_migrations_refuse_downgrade(self):
        for name in (
            "0023_missing_media_columns.py",
            "0024_provider_identity_runtime_access.py",
            "0025_track_cover_sources.py",
            "0026_application_runtime_grants.py",
            "0039_b2_artwork_mappings.py",
            "0040_atomic_artwork_tombstones.py",
            "0041_user_storage_quota.py",
            "0042_b2_transfer_budgets.py",
            "0043_read_track_artwork_holds.py",
            "0044_b2_multi_account_inventory.py",
            "0045_recording_upload_recovery.py",
            "0046_account_rls_remediation.py",
            "0047_recording_claim_completion_guards.py",
            "0048_track_cover_cache_reader.py",
            "0049_upload_queue_reconciliation.py",
            "0050_upload_retry_backoff.py",
            "0051_supabase_upload_reconciliation.py",
        ):
            with self.assertRaisesRegex(RuntimeError, "forward-only"):
                migration(name).downgrade()


class StagingPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.getuid() == 0 or not all(shutil.which(x) for x in ("initdb", "pg_ctl")):
            raise unittest.SkipTest("Requires non-root local PostgreSQL binaries")
        cls.directory = tempfile.TemporaryDirectory(prefix="vervfy-staging-test-")
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        subprocess.run(
            [
                "initdb",
                "-D",
                str(cls.root / "data"),
                "-A",
                "trust",
                "-U",
                "supabase_admin",
                "--no-locale",
                "--encoding=UTF8",
            ],
            env=env,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "pg_ctl",
                "-D",
                str(cls.root / "data"),
                "-l",
                str(cls.root / "log"),
                "-o",
                f"-p {POSTGRES_TEST_PORT} -k {cls.root} -c listen_addresses='' -c unix_socket_permissions=0700",
                "-w",
                "start",
            ],
            env=env,
            check=True,
            capture_output=True,
        )
        cls.addClassCleanup(
            subprocess.run,
            ["pg_ctl", "-D", str(cls.root / "data"), "-m", "fast", "-w", "stop"],
            env=env,
            check=True,
            capture_output=True,
        )
        cls.url = sa.URL.create(
            "postgresql+psycopg",
            username="supabase_admin",
            database="postgres",
            port=POSTGRES_TEST_PORT,
            query={"host": str(cls.root)},
        )
        cls.engine = sa.create_engine(cls.url)
        cls.addClassCleanup(cls.engine.dispose)
        with cls.engine.begin() as c:
            # Match the production split: supabase_admin is the bootstrap
            # superuser; postgres is a powerful but non-superuser role.
            c.exec_driver_sql("""
                CREATE ROLE postgres LOGIN CREATEDB CREATEROLE REPLICATION
                    BYPASSRLS NOSUPERUSER
            """)
            c.exec_driver_sql("""
                CREATE ROLE supabase_etl_admin LOGIN INHERIT NOSUPERUSER
                    BYPASSRLS REPLICATION
            """)
            c.exec_driver_sql("""
                CREATE ROLE supabase_read_only_user LOGIN INHERIT NOSUPERUSER
                    BYPASSRLS NOREPLICATION
            """)
            c.exec_driver_sql("""
                GRANT pg_read_all_data TO supabase_etl_admin
                    WITH ADMIN FALSE, INHERIT TRUE, SET TRUE
            """)
            c.exec_driver_sql("""
                GRANT pg_read_all_data TO supabase_read_only_user
                    WITH ADMIN FALSE, INHERIT TRUE, SET TRUE
            """)
            c.exec_driver_sql(
                "ALTER DATABASE postgres OWNER TO postgres"
            )
            c.exec_driver_sql(
                "CREATE ROLE migration_owner LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS"
            )
            c.exec_driver_sql(
                "CREATE ROLE vervfy_prod_migrator NOLOGIN NOSUPERUSER"
            )
            c.exec_driver_sql("GRANT CREATE ON DATABASE postgres TO migration_owner")
            c.exec_driver_sql("ALTER SCHEMA public OWNER TO pg_database_owner")
            c.exec_driver_sql("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            c.exec_driver_sql(
                "GRANT USAGE,CREATE ON SCHEMA public TO migration_owner"
            )
            # Match production Supabase role attributes: app_runtime is
            # LOGIN INHERIT; identity lookup is LOGIN NOINHERIT.
            c.exec_driver_sql(
                "CREATE ROLE app_runtime LOGIN INHERIT NOSUPERUSER NOBYPASSRLS"
            )
            c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO app_runtime"
            )
            c.exec_driver_sql(
                "CREATE ROLE google_auth_lookup LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS"
            )
            for name in ("anon", "authenticated", "service_role"):
                c.exec_driver_sql(
                    f"CREATE ROLE {name} NOLOGIN NOSUPERUSER NOBYPASSRLS"
                )
            c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO anon,authenticated,service_role"
            )
            for name in ("vervfy_identity_lookup_owner", "vervfy_identity_lookup"):
                c.exec_driver_sql(
                    f"CREATE ROLE {name} NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS"
                )
            c.exec_driver_sql(
                "CREATE ROLE vervfy_rls_data_owner NOLOGIN NOINHERIT "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION"
            )
            c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO vervfy_rls_data_owner"
            )
            for name in (
                "google_auth_lookup",
                "vervfy_identity_lookup_owner",
                "vervfy_identity_lookup",
                "vervfy_rls_data_owner",
            ):
                c.exec_driver_sql(
                    f"GRANT {name} TO postgres "
                    "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
                )
                c.execute(
                    sa.text("""
                    UPDATE pg_catalog.pg_auth_members
                    SET grantor='supabase_admin'::regrole
                    WHERE roleid=CAST(:role AS regrole)
                      AND member='postgres'::regrole
                      AND grantor=current_user::regrole
                """),
                    {"role": name},
                )
            c.exec_driver_sql("SET ROLE postgres")
            c.exec_driver_sql(
                "GRANT vervfy_identity_lookup_owner TO migration_owner "
                "WITH ADMIN FALSE, INHERIT FALSE, SET TRUE"
            )
            c.exec_driver_sql(
                "GRANT vervfy_rls_data_owner TO migration_owner "
                "WITH ADMIN FALSE, INHERIT FALSE, SET TRUE"
            )
            c.exec_driver_sql(
                "GRANT vervfy_identity_lookup TO google_auth_lookup "
                "WITH ADMIN FALSE, INHERIT TRUE, SET FALSE"
            )
            c.exec_driver_sql("RESET ROLE")
            c.exec_driver_sql("""
                UPDATE pg_catalog.pg_auth_members
                SET grantor='postgres'::regrole
                WHERE roleid IN (
                    'vervfy_identity_lookup_owner'::regrole,
                    'vervfy_rls_data_owner'::regrole
                )
                  AND member='migration_owner'::regrole
            """)

            # Provision storage capabilities through postgres, as in production.
            bootstrap = c.execute(sa.text("""
                SELECT current_user, current_role, rolsuper
                FROM pg_catalog.pg_roles
                WHERE rolname=current_user
            """)).one()
            if tuple(bootstrap) != ("supabase_admin", "supabase_admin", True):
                raise RuntimeError("Storage fixture requires its bootstrap superuser")
            c.exec_driver_sql("SET ROLE postgres")
            for name, login in (
                ("vervfy_storage_lifecycle_owner", "NOLOGIN"),
                ("vervfy_storage_cleanup", "NOLOGIN"),
                ("storage_cleanup_worker", "LOGIN"),
            ):
                c.exec_driver_sql(
                    f"CREATE ROLE {name} {login} NOINHERIT "
                    "NOSUPERUSER NOBYPASSRLS NOCREATEDB "
                    "NOCREATEROLE NOREPLICATION"
                )
            c.exec_driver_sql(
                "GRANT vervfy_storage_lifecycle_owner TO migration_owner "
                "WITH INHERIT FALSE, SET TRUE, ADMIN FALSE"
            )
            c.exec_driver_sql(
                "GRANT vervfy_storage_cleanup TO storage_cleanup_worker "
                "WITH INHERIT TRUE, SET FALSE, ADMIN FALSE"
            )
            c.exec_driver_sql("RESET ROLE")
            c.exec_driver_sql("""
                UPDATE pg_catalog.pg_auth_members
                SET grantor='postgres'::regrole
                WHERE (roleid='vervfy_storage_lifecycle_owner'::regrole
                       AND member='migration_owner'::regrole)
                   OR (roleid='vervfy_storage_cleanup'::regrole
                       AND member='storage_cleanup_worker'::regrole)
            """)
            recorded = c.execute(sa.text("""
                SELECT granted.rolname, member.rolname, grantor.rolname,
                       m.admin_option, m.inherit_option, m.set_option
                FROM pg_catalog.pg_auth_members AS m
                JOIN pg_catalog.pg_roles AS granted ON granted.oid=m.roleid
                JOIN pg_catalog.pg_roles AS member ON member.oid=m.member
                JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=m.grantor
                WHERE (granted.rolname, member.rolname) IN (
                    ('vervfy_storage_lifecycle_owner','migration_owner'),
                    ('vervfy_rls_data_owner','migration_owner'),
                    ('vervfy_storage_cleanup','storage_cleanup_worker')
                )
                ORDER BY granted.rolname
            """)).all()
            expected = [
                ("vervfy_rls_data_owner", "migration_owner", "postgres", False, False, True),
                ("vervfy_storage_cleanup", "storage_cleanup_worker", "postgres", False, True, False),
                ("vervfy_storage_lifecycle_owner", "migration_owner", "postgres", False, False, True),
            ]
            if [tuple(row) for row in recorded] != expected:
                raise RuntimeError(
                    "Storage fixture capability memberships differ from the "
                    f"reviewed graph: {recorded!r}"
                )

        cls.migration_url = cls.url.set(username="migration_owner").render_as_string(
            hide_password=False
        )
        # Both URLs are explicit local sockets; never consult a hosted URL.
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": cls.migration_url,
                "MIGRATION_DATABASE_URL": cls.migration_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")), PRE_ACCOUNT_MIGRATION_HEAD
            )
        import bcrypt

        cls.passwords = {
            "a": (
                "Synthetic-password-a",
                bcrypt.hashpw(
                    b"Synthetic-password-a", bcrypt.gensalt(rounds=4)
                ).decode(),
            ),
            "b": (
                "Synthetic-password-b",
                bcrypt.hashpw(
                    b"Synthetic-password-b", bcrypt.gensalt(rounds=4)
                ).decode(),
            ),
        }
        with cls.engine.begin() as c:
            c.execute(
                sa.text("""
                INSERT INTO users(id,username,username_key,password_hash,created_at)
                VALUES (:id,:username,:username,:password_hash,1)
            """),
                [
                    {
                        "id": user_id,
                        "username": f"synthetic-{user_id}",
                        "password_hash": password_hash,
                    }
                    for user_id, (_, password_hash) in cls.passwords.items()
                ],
            )
            for source in ("embedded", "user", "placeholder", "unknown"):
                c.execute(
                    sa.text("""
                    INSERT INTO tracks(
                        id,user_id,filename,title,artist,album,duration,has_cover,cover_source
                    ) VALUES (:s,'a','f','t','r','l',0,false,:s)
                """),
                    {"s": source},
                )
            c.exec_driver_sql("""
                INSERT INTO tracks(
                    id,user_id,filename,title,artist,album,duration,has_cover,cover_source
                ) VALUES ('track-b','b','f','t','r','l',0,false,'unknown')
            """)
            c.exec_driver_sql("""
                INSERT INTO playlists(id,user_id,name)
                VALUES ('playlist-a','a','Synthetic A'), ('playlist-b','b','Synthetic B')
            """)
            c.exec_driver_sql("""
                INSERT INTO playlist_tracks(playlist_id,track_id,position)
                VALUES ('playlist-a','embedded',0), ('playlist-b','track-b',0)
            """)
            c.exec_driver_sql("""
                INSERT INTO favorites(user_id,track_id)
                VALUES ('a','embedded'), ('b','track-b')
            """)
        with cls.engine.connect() as c:
            cls.pre_upgrade_snapshot = cls.account_snapshot(c)
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": cls.migration_url,
                "MIGRATION_DATABASE_URL": cls.migration_url,
            },
        ):
            config = Config(str(ROOT / "alembic.ini"))
            # Existing staging regression cases pin 0053 explicitly. The 0054
            # lookup regression opts into head so the broader fixture stays
            # stable while the new boundary receives real PostgreSQL coverage.
            target = getattr(cls, "migration_target", "0053_upload_job_worker")
            if target == "head":
                # Exercise a real 0040 -> 0041 upgrade with pre-existing rows,
                # then apply the final upload migrations at separate revision
                # boundaries so each upgrade is exercised on PostgreSQL.
                command.upgrade(config, "0040_atomic_artwork_tombstones")
                command.upgrade(config, "0041_user_storage_quota")
                command.upgrade(config, "0049_upload_queue_reconciliation")
                command.upgrade(config, "0050_upload_retry_backoff")
                command.upgrade(config, "0051_supabase_upload_recon")
                command.upgrade(config, "0052_upload_job_access")
                command.upgrade(config, "0053_upload_job_worker")
                command.upgrade(config, "0054_b2_track_lookup_requires_live_track")
                command.upgrade(config, "0055_listening_duration")
                command.upgrade(config, "0056_upload_maintenance_gate_rls")
            else:
                if target == "0050_upload_retry_backoff":
                    command.upgrade(config, "0049_upload_queue_reconciliation")
                command.upgrade(config, target)
        if target in ("head", "0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_upload_maintenance_gate_rls"):
            with cls.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                connection.exec_driver_sql(
                    "SELECT vervfy_storage.set_upload_jobs_maintenance(false)"
                )

    @staticmethod
    def account_snapshot(connection):
        return {
            table: connection.execute(sa.text(query)).all()
            for table, query in (
                ("users", "SELECT id, username, password_hash FROM users ORDER BY id"),
                ("tracks", "SELECT id, user_id FROM tracks ORDER BY id"),
                ("playlists", "SELECT id, user_id, name FROM playlists ORDER BY id"),
                (
                    "playlist_tracks",
                    "SELECT playlist_id, track_id, position FROM playlist_tracks ORDER BY playlist_id, track_id",
                ),
                (
                    "favorites",
                    "SELECT user_id, track_id FROM favorites ORDER BY user_id, track_id",
                ),
            )
        }

    def setUp(self):
        self.c = self.engine.connect()
        self.addCleanup(self.c.close)
        self.tx = self.c.begin()
        self.addCleanup(self.tx.rollback)

    def sql(self, sql):
        return self.c.exec_driver_sql(sql)

    def verify_0046_after(self, verifier=None):
        if verifier is None:
            verifier = migration("0046_account_rls_remediation.py")
        self.c.exec_driver_sql("SET LOCAL ROLE migration_owner")
        try:
            verifier._verify_after(self.c)
        finally:
            self.c.exec_driver_sql("RESET ROLE")

    def test_0046_accepts_effective_usage_without_public_grant_authority(self):
        verifier = migration("0046_account_rls_remediation.py")
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "CREATE ROLE limited_migration_login NOLOGIN NOSUPERUSER"
            )
            self.c.exec_driver_sql(
                "GRANT CREATE ON DATABASE postgres TO limited_migration_login"
            )
            self.c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public "
                "TO limited_migration_login,app_runtime,vervfy_rls_data_owner"
            )
            self.c.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA public FROM migration_owner"
            )
            self.c.exec_driver_sql("SET LOCAL ROLE limited_migration_login")
            try:
                self.assertFalse(self.c.execute(sa.text("""
                    SELECT EXISTS(
                        SELECT 1
                        FROM pg_catalog.pg_namespace AS n
                        CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) AS acl
                        WHERE n.nspname='public'
                          AND acl.grantee=current_user::regrole
                          AND acl.privilege_type='USAGE'
                          AND acl.is_grantable
                    )
                """)).scalar_one())
                verifier._check_migration_ddl_authority(self.c)
                verifier._check_public_schema_privileges(
                    self.c, require_owner_usage=True
                )
            finally:
                self.c.exec_driver_sql("RESET ROLE")

    def test_0046_preflight_blocks_missing_owner_effective_public_usage(self):
        verifier = migration("0046_account_rls_remediation.py")
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "CREATE ROLE limited_migration_login NOLOGIN NOSUPERUSER"
            )
            self.c.exec_driver_sql(
                "GRANT CREATE ON DATABASE postgres TO limited_migration_login"
            )
            self.c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public "
                "TO limited_migration_login,app_runtime"
            )
            self.c.exec_driver_sql(
                "REVOKE USAGE ON SCHEMA public "
                "FROM PUBLIC,vervfy_rls_data_owner"
            )
            self.c.exec_driver_sql("SET LOCAL ROLE limited_migration_login")
            try:
                verifier._check_migration_ddl_authority(self.c)
                self.assertFalse(self.c.execute(sa.text("""
                    SELECT pg_catalog.has_schema_privilege(
                        'vervfy_rls_data_owner','public','USAGE'
                    )
                """)).scalar_one())
                with self.assertRaisesRegex(
                    RuntimeError, "data owner require public schema USAGE"
                ):
                    verifier._check_public_schema_privileges(
                        self.c, require_owner_usage=True
                    )
            finally:
                self.c.exec_driver_sql("RESET ROLE")

    def test_existing_accounts_credentials_playlists_favorites_and_ownership_survive(
        self,
    ):
        self.assertEqual(self.account_snapshot(self.c), self.pre_upgrade_snapshot)
        self.assertEqual(
            self.sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD
        )
        self.assertEqual(
            tuple(self.sql(
                "SELECT tenant_limit_bytes,total_limit_bytes "
                "FROM vervfy_storage.quota_policy WHERE id=1"
            ).one()),
            (1_073_741_824, 10_737_418_240),
        )
        self.assertEqual(
            self.sql("SELECT tenant_limit FROM vervfy_b2.policy WHERE id=1").scalar_one(),
            1_073_741_824,
        )

        constraints = self.c.execute(
            sa.text("""
            SELECT conname, pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE contype = 'f'
              AND conrelid IN (
                  'tracks'::regclass, 'favorites'::regclass, 'playlists'::regclass,
                  'playlist_tracks'::regclass
              )
        """)
        ).all()
        definitions = {name: definition for name, definition in constraints}
        self.assertIn("fk_favorites_track_owner", definitions)
        self.assertRegex(
            definitions["fk_favorites_track_owner"].replace("public.", ""),
            r"FOREIGN KEY \(user_id, track_id\) REFERENCES tracks\(user_id, id\) ON DELETE CASCADE",
        )
        self.assertTrue(
            any(
                "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
                in definition
                for name, definition in constraints
                if name == "tracks_user_id_fkey"
            )
        )
        self.assertTrue(
            any(
                "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
                in definition
                for name, definition in constraints
                if name == "playlists_user_id_fkey"
            )
        )
        self.assertTrue(
            any(
                "FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE"
                in definition
                for name, definition in constraints
                if name == "playlist_tracks_playlist_id_fkey"
            )
        )
        mismatched_playlist_tracks = self.sql("""
            SELECT count(*)
            FROM playlist_tracks pt
            JOIN playlists p ON p.id = pt.playlist_id
            JOIN tracks t ON t.id = pt.track_id
            WHERE p.user_id <> t.user_id
        """).scalar_one()
        self.assertEqual(mismatched_playlist_tracks, 0)
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql("INSERT INTO favorites(user_id,track_id) VALUES ('a','track-b')")

        with patch.dict(os.environ, {"DATABASE_URL": self.migration_url}):
            from auth import verify_password

        for user_id, (password, password_hash) in self.passwords.items():
            stored_hash = self.c.execute(
                sa.text("SELECT password_hash FROM users WHERE id = :user_id"),
                {"user_id": user_id},
            ).scalar_one()
            self.assertEqual(stored_hash, password_hash)
            self.assertTrue(verify_password(password, stored_hash))
            self.assertFalse(verify_password("not-the-password", stored_hash))

    def test_google_identity_lookup_works_without_oauth_flow(self):
        issuer = "https://accounts.google.com"
        subject = "synthetic-google-subject-a"
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        self.c.execute(
            sa.text("""
                INSERT INTO provider_identities(issuer,subject,user_id,created_at)
                VALUES (:issuer,:subject,'a',1)
            """),
            {"issuer": issuer, "subject": subject},
        )
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE google_auth_lookup")

        from provider_identity_lookup import lookup_verified_google_identity

        self.assertEqual(
            lookup_verified_google_identity(self.c, issuer=issuer, subject=subject), "a"
        )
        self.assertIsNone(
            lookup_verified_google_identity(
                self.c, issuer=issuer, subject=subject.upper()
            )
        )

    def test_account_rls_and_scoped_auth_cache_apis(self):
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        self.assertEqual(self.sql("SELECT id FROM users ORDER BY id").scalars().all(), ["a"])
        self.assertEqual(
            self.sql("SELECT count(*) FROM users WHERE id='b'").scalar_one(), 0
        )
        self.assertEqual(
            tuple(
                self.sql(
                    "SELECT id,username,password_hash,session_version "
                    "FROM vervfy_rls.lookup_user_for_login('synthetic-b')"
                ).one()
            ),
            ("b", "synthetic-b", self.passwords["b"][1], 0),
        )
        self.assertEqual(self.sql("SELECT vervfy_rls.count_users()").scalar_one(), 2)

        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql(
                "INSERT INTO users(id,username,username_key,password_hash,created_at) "
                "VALUES ('cross-account','x','x','hash',1)"
            )

        self.sql("""
            INSERT INTO auth_sessions(id,user_id,created_at,expires_at)
            VALUES ('session-a','a',1,9999999999)
        """)
        self.sql("SELECT set_config('app.current_session_id','session-a',true)")
        self.assertEqual(
            self.sql("SELECT user_id FROM auth_sessions").scalar_one(), "a"
        )
        self.sql("SELECT set_config('app.current_session_id','session-b',true)")
        self.assertEqual(
            self.sql("SELECT count(*) FROM auth_sessions").scalar_one(), 0
        )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql(
                "INSERT INTO auth_sessions(id,user_id,created_at,expires_at) "
                "VALUES ('session-b','b',1,9999999999)"
            )

        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql("SELECT * FROM artist_images")
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql("SELECT * FROM track_cover_cache")
        self.sql("""
            SELECT vervfy_rls.save_artist_image(
                'synthetic-artist','id','https://example.test/a.jpg',NULL,
                'found',now()
            )
        """)
        self.assertEqual(
            self.sql("""
                SELECT image_url FROM vervfy_rls.artist_images_for_names(
                    ARRAY['synthetic-artist']::text[]
                )
            """).scalar_one(),
            "https://example.test/a.jpg",
        )
        self.assertEqual(
            self.sql("""
                SELECT count(*) FROM vervfy_rls.artist_images_for_names(
                    array_fill('synthetic-artist'::text, ARRAY[500])
                )
            """).scalar_one(),
            1,
        )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql("""
                SELECT * FROM vervfy_rls.artist_images_for_names(
                    array_fill('synthetic-artist'::text, ARRAY[501])
                )
            """)
        self.sql("""
            SELECT vervfy_rls.save_track_cover(
                repeat('a',64),'artist','title','album',
                'https://example.test/c.jpg','found',now()
            )
        """)
        self.assertEqual(
            self.sql("""
                SELECT cover_url FROM vervfy_cover_cache.track_covers_for_keys(
                    ARRAY[repeat('a',64)]::text[]
                )
            """).scalar_one(),
            "https://example.test/c.jpg",
        )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql("""
                SELECT * FROM vervfy_cover_cache.track_covers_for_keys(
                    array_fill(repeat('a',64)::text, ARRAY[501])
                )
            """)

        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql("SELECT * FROM alembic_version")
        self.sql("RESET ROLE")

        for role in ("anon", "authenticated", "service_role"):
            self.sql(f"SET LOCAL ROLE {role}")
            with self.assertRaises(DBAPIError), self.c.begin_nested():
                self.sql("SELECT * FROM users")
            with self.assertRaises(DBAPIError), self.c.begin_nested():
                self.sql("""
                    SELECT * FROM vervfy_cover_cache.track_covers_for_keys(
                        ARRAY[repeat('a',64)]::text[]
                    )
                """)
            self.sql("RESET ROLE")

        self.sql("SET LOCAL ROLE migration_owner")
        self.assertEqual(
            self.sql("SELECT count(*) FROM users").scalar_one(), 2
        )
        self.assertEqual(
            self.sql("SELECT version_num FROM alembic_version").scalar_one(), HEAD
        )

    def test_account_auth_functions_match_store_caller_contracts(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql("""
                UPDATE public.users
                SET email='synthetic-a@example.test',email_verified=true
                WHERE id='a'
            """)
            self.c.exec_driver_sql("""
                UPDATE public.users
                SET email='synthetic-b@example.test',email_verified=false
                WHERE id='b'
            """)
            self.sql("SET LOCAL ROLE app_runtime")

            result = self.c.execute(
                sa.text("""
                    SELECT user_id,email_verified
                    FROM vervfy_rls.password_reset_account(:email)
                """),
                {"email": "synthetic-b@example.test"},
            ).mappings().one_or_none()
            self.assertIsNotNone(result)
            self.assertEqual(
                (result["user_id"], result["email_verified"]), ("b", False)
            )
            self.assertIsNone(
                self.c.execute(
                    sa.text("""
                        SELECT user_id,email_verified
                        FROM vervfy_rls.password_reset_account(:email)
                    """),
                    {"email": "missing@example.test"},
                ).mappings().one_or_none()
            )

            self.assertTrue(self.c.execute(
                sa.text("SELECT vervfy_rls.email_in_use(:email,:user_id)"),
                {"email": "SYNTHETIC-B@EXAMPLE.TEST", "user_id": None},
            ).scalar_one())
            self.assertFalse(self.c.execute(
                sa.text("SELECT vervfy_rls.email_in_use(:email,:user_id)"),
                {"email": "synthetic-b@example.test", "user_id": "b"},
            ).scalar_one())
            self.assertFalse(self.c.execute(
                sa.text("SELECT vervfy_rls.email_in_use(:email,:user_id)"),
                {"email": None, "user_id": None},
            ).scalar_one())

            self.sql("RESET ROLE")
            self.c.exec_driver_sql(
                "UPDATE public.users SET password_hash=NULL WHERE id='b'"
            )
            self.sql("SET LOCAL ROLE app_runtime")
            missing_password_account = self.c.execute(
                sa.text("""
                    SELECT user_id,email_verified
                    FROM vervfy_rls.password_reset_account(:email)
                """),
                {"email": "synthetic-b@example.test"},
            ).mappings().one_or_none()
            self.assertIsNone(missing_password_account)

    def test_account_rls_verifier_rejects_unexpected_functions(self):
        self.sql("""
            CREATE FUNCTION vervfy_rls.unexpected()
            RETURNS integer LANGUAGE sql AS 'SELECT 1'
        """)
        with self.assertRaisesRegex(RuntimeError, "SECURITY DEFINER function signatures"):
            self.verify_0046_after()

    def test_account_rls_verifier_rejects_unexpected_policy(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "CREATE POLICY unexpected_policy ON public.users "
                "FOR SELECT TO app_runtime USING (true)"
            )
            with self.assertRaisesRegex(RuntimeError, "policy definitions are incorrect"):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_unexpected_data_owner_grant(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT DELETE ON public.artist_images TO vervfy_rls_data_owner"
            )
            with self.assertRaisesRegex(
                RuntimeError, "direct table ACLs are not exact"
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_unexpected_direct_table_acl(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT SELECT ON public.artist_images TO anon"
            )
            with self.assertRaisesRegex(
                RuntimeError, "direct table ACLs are not exact"
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_direct_postgres_table_acl(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT SELECT ON public.artist_images TO postgres"
            )
            with self.assertRaisesRegex(
                RuntimeError, "direct table ACLs are not exact"
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rechecks_runtime_memberships(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT app_runtime TO google_auth_lookup "
                "WITH INHERIT TRUE, SET FALSE"
            )
            with self.assertRaisesRegex(
                RuntimeError, "app_runtime"
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_grantable_private_schema_acl(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA vervfy_rls TO app_runtime WITH GRANT OPTION"
            )
            with self.assertRaisesRegex(
                RuntimeError, "private schema ACLs are not exact"
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_public_private_schema_acl(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql("GRANT USAGE ON SCHEMA vervfy_rls TO PUBLIC")
            with self.assertRaisesRegex(RuntimeError, "private schema ACLs"):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_public_column_acl(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT SELECT(username) ON public.users TO PUBLIC"
            )
            with self.assertRaisesRegex(RuntimeError, "column privileges are incorrect"):
                self.verify_0046_after()

    def test_account_rls_verifier_requires_public_schema_usage_for_owner(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "REVOKE USAGE ON SCHEMA public "
                "FROM PUBLIC,vervfy_rls_data_owner"
            )
            with self.assertRaisesRegex(RuntimeError, "require public schema USAGE"):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_inherited_private_schema_usage(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql("CREATE ROLE unexpected_schema_reader NOLOGIN")
            self.c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA vervfy_rls TO unexpected_schema_reader"
            )
            self.c.exec_driver_sql(
                "GRANT unexpected_schema_reader TO google_auth_lookup "
                "WITH INHERIT TRUE, SET FALSE"
            )
            with self.assertRaisesRegex(
                RuntimeError, "Unexpected roles can access schema vervfy_rls"
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_inherited_lifecycle_column_access(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql("CREATE ROLE unexpected_column_reader NOLOGIN")
            self.c.exec_driver_sql(
                "GRANT SELECT(username) ON public.users TO unexpected_column_reader"
            )
            self.c.exec_driver_sql(
                "GRANT unexpected_column_reader TO vervfy_storage_lifecycle_owner "
                "WITH INHERIT TRUE, SET FALSE"
            )
            self.assertTrue(self.c.execute(sa.text("""
                SELECT pg_catalog.has_column_privilege(
                    'vervfy_storage_lifecycle_owner',
                    'public.users','username','SELECT'
                )
            """)).scalar_one())
            with self.assertRaisesRegex(
                RuntimeError,
                "Unexpected memberships held by vervfy_storage_lifecycle_owner",
            ):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_unexpected_function_grantee(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "CREATE ROLE rls_unexpected_function_reader NOLOGIN"
            )
            self.c.exec_driver_sql(
                "GRANT EXECUTE ON FUNCTION "
                "vervfy_rls.lookup_user_for_login(text) "
                "TO rls_unexpected_function_reader"
            )
            with self.assertRaisesRegex(RuntimeError, "function ACLs are not exact"):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_changed_security_definer_body(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_rls TO vervfy_rls_data_owner"
            )
            self.c.exec_driver_sql("SET LOCAL ROLE vervfy_rls_data_owner")
            self.c.exec_driver_sql("""
                CREATE OR REPLACE FUNCTION vervfy_rls.count_users()
                RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER
                SET search_path=pg_catalog,pg_temp AS $$
                    SELECT 0::bigint
                $$
            """)
            self.c.exec_driver_sql("RESET ROLE")
            with self.assertRaisesRegex(RuntimeError, "function bodies are incorrect"):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_unsafe_function_search_path(self):
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_rls TO vervfy_rls_data_owner"
            )
            self.c.exec_driver_sql("SET LOCAL ROLE vervfy_rls_data_owner")
            self.c.exec_driver_sql("""
                CREATE OR REPLACE FUNCTION vervfy_rls.count_users()
                RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER
                SET search_path=public,pg_temp AS $$
                    SELECT count(*) FROM public.users
                $$
            """)
            self.c.exec_driver_sql("RESET ROLE")
            with self.assertRaisesRegex(RuntimeError, "function ACLs are incorrect"):
                self.verify_0046_after()

    def test_account_rls_verifier_rejects_schema_create_privileges(self):
        verifier = migration("0046_account_rls_remediation.py")
        for role in (
            "app_runtime",
            "anon",
            "authenticated",
            "service_role",
            "vervfy_rls_data_owner",
        ):
            with (
                self.subTest(role=role),
                self.assertRaisesRegex(RuntimeError, "private schema ACLs"),
                self.c.begin_nested(),
            ):
                self.c.exec_driver_sql(
                    f"GRANT CREATE ON SCHEMA vervfy_rls TO {role}"
                )
                self.verify_0046_after(verifier)

    def test_account_rls_rejects_public_schema_create_privileges(self):
        verifier = migration("0046_account_rls_remediation.py")
        cases = [
            (
                ("GRANT CREATE ON SCHEMA public TO PUBLIC",),
                "PUBLIC has CREATE on public schema",
            )
        ] + [
            (
                (f"GRANT CREATE ON SCHEMA public TO {role}",),
                "effective CREATE on public schema",
            )
            for role in (
                "app_runtime",
                "google_auth_lookup",
                "vervfy_identity_lookup_owner",
                "vervfy_identity_lookup",
                "vervfy_rls_data_owner",
                "vervfy_storage_lifecycle_owner",
                "vervfy_storage_cleanup",
                "storage_cleanup_worker",
                "anon",
                "authenticated",
                "service_role",
            )
        ] + [
            (
                ("ALTER ROLE app_runtime SUPERUSER",),
                "Unexpected superuser roles: app_runtime",
            ),
            (
                ("CREATE ROLE unlisted_app_admin LOGIN SUPERUSER",),
                "Unexpected superuser roles: unlisted_app_admin",
            ),
            (
                (
                    "CREATE ROLE unlisted_superuser NOLOGIN SUPERUSER",
                    "CREATE ROLE unlisted_superuser_bridge NOLOGIN",
                    (
                        "GRANT unlisted_superuser TO unlisted_superuser_bridge "
                        "WITH INHERIT FALSE, SET TRUE"
                    ),
                    (
                        "GRANT unlisted_superuser_bridge TO app_runtime "
                        "WITH INHERIT FALSE, SET TRUE"
                    ),
                ),
                (
                    "Unexpected superuser roles: unlisted_superuser"
                ),
            ),
            (
                (
                    "CREATE ROLE runtime_public_creator NOLOGIN",
                    "GRANT CREATE ON SCHEMA public TO runtime_public_creator",
                    (
                        "GRANT runtime_public_creator TO app_runtime "
                        "WITH INHERIT TRUE, SET FALSE"
                    ),
                ),
                "effective CREATE on public schema: app_runtime",
            ),
            (
                ("GRANT migration_owner TO anon WITH INHERIT FALSE, SET TRUE",),
                (
                    "Unexpected or missing SET ROLE paths to public CREATE holders: "
                    "anon -> migration_owner"
                ),
            ),
            (
                (
                    "CREATE ROLE unlisted_app_role NOLOGIN",
                    (
                        "GRANT migration_owner TO unlisted_app_role "
                        "WITH INHERIT FALSE, SET TRUE"
                    ),
                ),
                (
                    "Unexpected or missing SET ROLE paths to public CREATE holders: "
                    "unlisted_app_role -> migration_owner"
                ),
            ),
            (
                (
                    "CREATE ROLE unlisted_app_identity NOLOGIN",
                    "CREATE ROLE unlisted_app_group NOLOGIN",
                    (
                        "GRANT migration_owner TO unlisted_app_group "
                        "WITH INHERIT FALSE, SET TRUE"
                    ),
                    (
                        "GRANT unlisted_app_group TO unlisted_app_identity "
                        "WITH INHERIT FALSE, SET TRUE"
                    ),
                ),
                (
                    "Unexpected or missing SET ROLE paths to public CREATE holders: "
                    ".*unlisted_app_identity -> migration_owner"
                ),
            ),
            (
                (
                    "CREATE ROLE unlisted_public_creator NOLOGIN",
                    "CREATE ROLE unlisted_public_group NOLOGIN",
                    "CREATE ROLE unlisted_app_no_login NOLOGIN",
                    (
                        "GRANT CREATE ON SCHEMA public "
                        "TO unlisted_public_creator"
                    ),
                    (
                        "GRANT unlisted_public_creator TO unlisted_public_group "
                        "WITH INHERIT TRUE, SET FALSE"
                    ),
                    (
                        "GRANT unlisted_public_group TO unlisted_app_no_login "
                        "WITH INHERIT TRUE, SET FALSE"
                    ),
                ),
                (
                    "Unexpected roles have effective CREATE on public schema: "
                    ".*unlisted_app_no_login"
                ),
            ),
            (
                (
                    "CREATE ROLE unexpected_app_role NOLOGIN",
                    "GRANT CREATE ON SCHEMA public TO unexpected_app_role",
                ),
                (
                    "Unexpected roles have effective CREATE on public schema: "
                    "unexpected_app_role"
                ),
            ),
        ]
        for statements, message in cases:
            with (
                self.subTest(statements=statements),
                self.assertRaisesRegex(RuntimeError, message),
                self.c.begin_nested(),
            ):
                for statement in statements:
                    self.c.exec_driver_sql(statement)
                self.c.exec_driver_sql("SET LOCAL ROLE migration_owner")
                try:
                    verifier._check_public_schema_privileges(self.c)
                finally:
                    self.c.exec_driver_sql("RESET ROLE")

    def test_account_rls_preflight_rejects_existing_private_schema(self):
        verifier = migration("0046_account_rls_remediation.py")
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            verifier._check_private_schema_absent(self.c)

    def test_account_rls_preflight_rejects_non_table_target(self):
        verifier = migration("0046_account_rls_remediation.py")
        with (
            self.c.begin_nested(),
            patch.object(verifier, "TABLES", ("preflight_not_table",)),
            self.assertRaisesRegex(
                RuntimeError, "ordinary or partitioned tables"
            ),
        ):
            self.c.exec_driver_sql(
                "CREATE VIEW public.preflight_not_table AS SELECT 1 AS id"
            )
            verifier._check_tables(self.c)

    def test_account_rls_preflight_rejects_extra_lifecycle_role_member(self):
        verifier = migration("0046_account_rls_remediation.py")
        with (
            self.assertRaisesRegex(RuntimeError, "membership graph"),
            self.c.begin_nested(),
        ):
            self.c.exec_driver_sql("CREATE ROLE unexpected_lifecycle_member NOLOGIN")
            self.c.exec_driver_sql(
                "GRANT vervfy_storage_lifecycle_owner TO unexpected_lifecycle_member "
                "WITH INHERIT TRUE, SET FALSE"
            )
            verifier._check_lifecycle_owner_memberships(self.c)

    def test_account_rls_preflight_rejects_owner_function_default_acl(self):
        verifier = migration("0046_account_rls_remediation.py")
        with (
            self.assertRaisesRegex(RuntimeError, "function default privileges"),
            self.c.begin_nested(),
        ):
            self.c.exec_driver_sql("SET LOCAL ROLE vervfy_rls_data_owner")
            self.c.exec_driver_sql(
                "ALTER DEFAULT PRIVILEGES FOR ROLE vervfy_rls_data_owner "
                "GRANT EXECUTE ON FUNCTIONS TO anon"
            )
            self.c.exec_driver_sql("RESET ROLE")
            verifier._check_owner_function_defaults(self.c)

    def test_account_rls_postflight_checks_public_schema_privileges(self):
        verifier = migration("0046_account_rls_remediation.py")
        with (
            self.assertRaisesRegex(RuntimeError, "effective CREATE on public schema"),
            self.c.begin_nested(),
        ):
            self.c.exec_driver_sql(
                "GRANT CREATE ON SCHEMA public TO app_runtime"
            )
            self.verify_0046_after(verifier)

    def test_account_rls_preflight_accepts_exact_supabase_runtime_membership(self):
        verifier = migration("0046_account_rls_remediation.py")
        with self.c.begin_nested():
            self.c.exec_driver_sql(
                "GRANT app_runtime TO postgres "
                "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
            )
            self.c.exec_driver_sql("""
                UPDATE pg_catalog.pg_auth_members
                SET grantor='supabase_admin'::regrole
                WHERE roleid='app_runtime'::regrole
                  AND member='postgres'::regrole
                  AND grantor=current_user::regrole
            """)
            verifier._check_runtime_role(self.c)

    def test_account_rls_preflight_rejects_noncanonical_runtime_memberships(self):
        verifier = migration("0046_account_rls_remediation.py")
        cases = (
            ("wrong grantor", "ADMIN TRUE, INHERIT FALSE, SET FALSE", False),
            ("no admin option", "ADMIN FALSE, INHERIT FALSE, SET FALSE", True),
            ("inherit enabled", "ADMIN TRUE, INHERIT TRUE, SET FALSE", True),
            ("set enabled", "ADMIN TRUE, INHERIT FALSE, SET TRUE", True),
        )

        for label, options, provider_grantor in cases:
            with self.subTest(edge=label):
                savepoint = self.c.begin_nested()
                try:
                    self.c.exec_driver_sql(
                        "GRANT app_runtime TO postgres WITH " + options
                    )
                    if provider_grantor:
                        self.c.exec_driver_sql("""
                            UPDATE pg_catalog.pg_auth_members
                            SET grantor='supabase_admin'::regrole
                            WHERE roleid='app_runtime'::regrole
                              AND member='postgres'::regrole
                              AND grantor=current_user::regrole
                        """)
                    elif label == "wrong grantor":
                        self.c.exec_driver_sql("""
                            UPDATE pg_catalog.pg_auth_members
                            SET grantor='postgres'::regrole
                            WHERE roleid='app_runtime'::regrole
                              AND member='postgres'::regrole
                              AND grantor=current_user::regrole
                        """)
                    with self.assertRaisesRegex(RuntimeError, "app_runtime"):
                        verifier._check_runtime_role(self.c)
                finally:
                    savepoint.rollback()

        for label, setup in (
            (
                "other incoming member",
                (
                    "CREATE ROLE app_runtime_other_member NOLOGIN",
                    "GRANT app_runtime TO app_runtime_other_member "
                    + "WITH ADMIN FALSE, INHERIT FALSE, SET FALSE",
                ),
            ),
            (
                "outgoing membership",
                (
                    "CREATE ROLE app_runtime_other_group NOLOGIN",
                    "GRANT app_runtime_other_group TO app_runtime "
                    + "WITH ADMIN FALSE, INHERIT FALSE, SET FALSE",
                ),
            ),
        ):
            with self.subTest(edge=label):
                savepoint = self.c.begin_nested()
                try:
                    for statement in setup:
                        self.c.exec_driver_sql(statement)
                    with self.assertRaisesRegex(RuntimeError, "app_runtime"):
                        verifier._check_runtime_role(self.c)
                finally:
                    savepoint.rollback()

        with (
            self.assertRaisesRegex(RuntimeError, "app_runtime"),
            self.c.begin_nested(),
        ):
            self.c.exec_driver_sql("ALTER ROLE app_runtime BYPASSRLS")
            verifier._check_runtime_role(self.c)

    def test_backend_rls_context_is_transaction_local(self):
        from sqlalchemy.orm import sessionmaker

        import db

        app_engine = sa.create_engine(
            self.url.set(username="app_runtime"), pool_size=1, max_overflow=0
        )
        self.addCleanup(app_engine.dispose)
        sessions = sessionmaker(bind=app_engine, expire_on_commit=False)
        sa.event.listen(sessions, "after_begin", db.set_database_tenant)

        with sessions() as session:
            session.info.update(tenant_id="a", session_id="session-a")
            with session.begin():
                context = session.execute(sa.text("""
                    SELECT current_setting('app.current_user_id',true),
                           current_setting('app.current_session_id',true)
                """)).one()
                self.assertEqual(tuple(context), ("a", "session-a"))
                self.assertEqual(
                    session.scalars(sa.text("SELECT id FROM users ORDER BY id")).all(),
                    ["a"],
                )

            session.info.update(tenant_id="b", session_id="session-b")
            with session.begin():
                context = session.execute(sa.text("""
                    SELECT current_setting('app.current_user_id',true),
                           current_setting('app.current_session_id',true)
                """)).one()
                self.assertEqual(tuple(context), ("b", "session-b"))
                self.assertEqual(
                    session.scalars(sa.text("SELECT id FROM users ORDER BY id")).all(),
                    ["b"],
                )

            session.info.clear()
            with session.begin():
                context = session.execute(sa.text("""
                    SELECT current_setting('app.current_user_id',true),
                           current_setting('app.current_session_id',true)
                """)).one()
                self.assertTrue(all(value in (None, "") for value in context))
                self.assertEqual(
                    session.scalars(sa.text("SELECT id FROM users ORDER BY id")).all(),
                    [],
                )

    def test_upgrade_functions_do_not_drop_or_delete_account_data(self):
        destructive_sql = re.compile(
            r"\b(?:DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?|DROP\s+TABLE)\s+"
            r'(?:(?:ONLY\s+)?(?:(?:public|vervfy_auth)\s*\.\s*)?)["`]?'
            r"(" + "|".join(sorted(ACCOUNT_TABLES)) + r")\b",
            re.IGNORECASE,
        )
        dropped_account_columns = re.compile(
            r"\bALTER\s+TABLE\s+(?:ONLY\s+)?"
            r'(?:(?:public|vervfy_auth)\s*\.\s*)?["`]?'
            r"(" + "|".join(sorted(ACCOUNT_TABLES)) + r")\b.*?\bDROP\s+COLUMN\b",
            re.IGNORECASE | re.DOTALL,
        )
        violations = []
        for path in sorted((ROOT / "alembic/versions").glob("*.py")):
            module = ast.parse(path.read_text(), filename=str(path))
            upgrade = next(
                node
                for node in module.body
                if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
            )
            for node in ast.walk(upgrade):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "drop_table" and node.args:
                        target = node.args[0]
                        if (
                            isinstance(target, ast.Constant)
                            and target.value in ACCOUNT_TABLES
                        ):
                            violations.append(
                                f"{path.name}: drop_table({target.value})"
                            )
                    if node.func.attr == "drop_column" and node.args:
                        target = node.args[0]
                        if (
                            isinstance(target, ast.Constant)
                            and target.value in ACCOUNT_TABLES
                        ):
                            violations.append(
                                f"{path.name}: drop_column from {target.value}"
                            )
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and (
                        destructive_sql.search(node.value)
                        or dropped_account_columns.search(node.value)
                    )
                ):
                    violations.append(f"{path.name}: destructive SQL on account table")
        self.assertEqual(violations, [])

    def denied(self, sql):
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.sql(sql)

    def test_sources_preserved_generated_insert_and_invalid_rejected(self):
        self.assertEqual(
            self.sql(
                "SELECT cover_source FROM tracks WHERE user_id='a' ORDER BY cover_source"
            )
            .scalars()
            .all(),
            ["embedded", "placeholder", "unknown", "user"],
        )
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        for source in ("generated", "upload", "musicbrainz", "audiodb"):
            self.c.execute(
                sa.text(
                    "INSERT INTO tracks(id,user_id,filename,title,artist,album,duration,has_cover,cover_source) VALUES (:s,'a','f','t','r','l',0,false,:s)"
                ),
                {"s": source},
            )
        self.sql("UPDATE tracks SET cover_source=NULL WHERE id='generated'")
        self.denied("UPDATE tracks SET cover_source='invalid'")
        self.assertEqual(self.sql("SELECT count(*) FROM tracks").scalar_one(), 8)

    def test_runtime_grants_rls_and_lookup_boundaries(self):
        grants = migration("0026_application_runtime_grants.py")
        for table in grants.CRUD_TABLES + grants.CACHE_TABLES:
            for privilege in (
                "SELECT",
                "INSERT",
                "UPDATE",
                "DELETE",
                "TRUNCATE",
                "REFERENCES",
                "TRIGGER",
            ):
                actual = self.c.execute(
                    sa.text("SELECT has_table_privilege(:role,:table,:p)"),
                    {"role": "app_runtime", "table": table, "p": privilege},
                ).scalar_one()
                self.assertEqual(
                    actual,
                    (
                        privilege in ("SELECT", "INSERT", "UPDATE")
                        or (privilege == "DELETE" and table in grants.CRUD_TABLES)
                    )
                    and table not in grants.CACHE_TABLES
                    and table != "upload_jobs",
                    (table, privilege),
                )
        rls_tables = set(
            self.sql("""
            SELECT relname FROM pg_class
            WHERE relnamespace='public'::regnamespace
              AND relrowsecurity AND relforcerowsecurity
        """).scalars()
        )
        self.assertEqual(
            rls_tables,
            {
                "tracks",
                "favorites",
                "playlists",
                "playlist_tracks",
                "upload_jobs",
                "artist_photos",
                "track_listens",
                "provider_identities",
                "webauthn_handles",
                "webauthn_credentials",
                "account_action_intents",
                "account_verification_proofs",
                "account_recovery_codes",
                "account_recovery_states",
                "webauthn_enrollments",
                "users",
                "artist_images",
                "track_cover_cache",
                "auth_sessions",
                "alembic_version",
            },
        )
        self.assertFalse(
            self.sql(
                "SELECT has_table_privilege('app_runtime','alembic_version','SELECT')"
            ).scalar_one()
        )
        self.sql("SET LOCAL ROLE app_runtime")
        self.assertEqual(self.sql("SELECT count(*) FROM tracks").scalar_one(), 0)
        self.sql("SELECT set_config('app.current_user_id','b',true)")
        self.assertEqual(self.sql("DELETE FROM tracks WHERE id='embedded'").rowcount, 0)
        self.denied(
            "INSERT INTO tracks(id,user_id,filename,title,artist,album,duration,has_cover,cover_source) VALUES ('cross','a','f','t','r','l',0,false,'generated')"
        )
        self.sql("SELECT set_config('app.current_user_id','new',true)")
        self.sql(
            "INSERT INTO users(id,username,username_key,password_hash,created_at) VALUES ('new','new','new','hash',1)"
        )
        self.assertEqual(self.sql("DELETE FROM users WHERE id='new'").rowcount, 1)
        self.sql("SELECT set_config('app.current_user_id','b',true)")
        self.denied(
            "INSERT INTO provider_identities VALUES ('https://accounts.google.com','wrong','a',1)"
        )
        self.sql(
            "INSERT INTO provider_identities VALUES ('https://accounts.google.com','sub-b','b',1)"
        )
        self.denied("UPDATE provider_identities SET subject='changed'")
        self.denied(
            "SELECT vervfy_auth.lookup_provider_identity('https://accounts.google.com','sub-b')"
        )
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE google_auth_lookup")
        self.assertEqual(
            self.sql(
                "SELECT vervfy_auth.lookup_provider_identity('https://accounts.google.com','sub-b')"
            ).scalar_one(),
            "b",
        )
        self.assertIsNone(
            self.sql(
                "SELECT vervfy_auth.lookup_provider_identity('https://accounts.google.com','SUB-B')"
            ).scalar_one()
        )
        self.denied("SELECT * FROM public.provider_identities")
        # SET ROLE authorization uses session_user, not current_user. Test
        # escalation on a real restricted login, not the administrator session.
        login_engine = sa.create_engine(self.url.set(username="google_auth_lookup"))
        try:
            with (
                login_engine.connect() as login,
                self.assertRaises(DBAPIError),
            ):
                login.exec_driver_sql("SET ROLE vervfy_identity_lookup_owner")
        finally:
            login_engine.dispose()

    def test_web_authn_downgrade_refuses_retained_recovery_and_enrollment_data(self):
        self.sql("""
            INSERT INTO account_recovery_codes(id, user_id, code_hash, created_at)
            VALUES (
                'retained-recovery-code', 'a',
                decode(repeat('00', 32), 'hex'), 1
            )
        """)
        with (
            self.assertRaisesRegex(RuntimeError, "security data exists"),
            Operations.context(MigrationContext.configure(self.c)),
        ):
            migration("0027_webauthn_foundation.py").downgrade()

        self.sql("""
            INSERT INTO webauthn_enrollments(
                id, user_id, session_binding, session_version, method,
                signup_transaction, created_at, expires_at
            ) VALUES (
                'retained-enrollment', 'a', 'session-binding', 1, 'password',
                NULL, 1, 301
            )
        """)
        with (
            self.assertRaisesRegex(
                RuntimeError, "retained enrollment/recovery security data"
            ),
            Operations.context(MigrationContext.configure(self.c)),
        ):
            migration("0028_webauthn_enrollment.py").downgrade()

    def test_sequences_are_scoped_and_only_usage_is_granted(self):
        self.sql("SET LOCAL ROLE migration_owner")
        self.sql("ALTER TABLE users ADD COLUMN test_serial bigserial")
        self.sql("CREATE SEQUENCE unrelated_sequence")
        self.sql("GRANT ALL ON SEQUENCE users_test_serial_seq TO app_runtime")
        with Operations.context(MigrationContext.configure(self.c)):
            migration("0026_application_runtime_grants.py").upgrade()
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT nextval('users_test_serial_seq')")
        self.denied("SELECT setval('users_test_serial_seq',100)")
        self.denied("SELECT nextval('unrelated_sequence')")
        self.denied("CREATE TABLE public.unapproved(id int)")

    def test_installed_storage_acl_inventory_matches_reviewed_allowlist(self):
        spec = importlib.util.spec_from_file_location(
            "storage_production_runner_acl_integration",
            ROOT / "scripts/storage_production_migration.py",
        )
        runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = runner
        spec.loader.exec_module(runner)
        runner._check_storage_acl_inventory(
            self.c,
            owner="vervfy_storage_lifecycle_owner",
            executor="vervfy_storage_cleanup",
            worker="storage_cleanup_worker",
        )

    def test_concurrent_upload_claimers_cannot_claim_the_same_job(self):
        user_id = "queueclaim-user"
        job_id = "queueclaim-job"

        def claim(connection):
            connection.exec_driver_sql("SET LOCAL ROLE storage_cleanup_worker")
            return connection.execute(
                sa.text("""
                SELECT * FROM vervfy_storage.claim_upload_job(
                    :lease_seconds,:max_attempts
                )
            """),
                {"lease_seconds": 60, "max_attempts": 3},
            ).mappings().one_or_none()

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("""
                INSERT INTO users(id,username,username_key,password_hash,created_at)
                VALUES (:id,:username,:username,'synthetic',1)
            """),
                    {"id": user_id, "username": "queueclaim-test"},
                )
                connection.execute(
                    sa.text("""
                INSERT INTO upload_jobs(id,user_id,filename,storage_path,created_at)
                VALUES (:id,:user_id,'synthetic.mp3',NULL,1)
            """),
                    {"id": job_id, "user_id": user_id},
                )
            with self.engine.connect() as first, self.engine.connect() as second:
                first_transaction = first.begin()
                try:
                    first_claim = claim(first)
                    self.assertIsNotNone(first_claim)
                    self.assertEqual(first_claim["job_id"], job_id)

                    with second.begin():
                        duplicate = claim(second)
                    self.assertIsNone(duplicate)
                    first_transaction.commit()

                    with second.begin():
                        duplicate = claim(second)
                    self.assertIsNone(duplicate)
                finally:
                    if first_transaction.is_active:
                        first_transaction.rollback()
        finally:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("DELETE FROM upload_jobs WHERE id=:id"), {"id": job_id}
                )
                connection.execute(
                    sa.text("DELETE FROM users WHERE id=:id"), {"id": user_id}
                )

    def test_expired_upload_claims_recover_and_exhaust_retries(self):
        user_id = "queue-recovery-user"
        job_id = "queue-recovery-job"

        def claim(connection):
            connection.exec_driver_sql("SET LOCAL ROLE storage_cleanup_worker")
            return connection.execute(
                sa.text("""
                SELECT * FROM vervfy_storage.claim_upload_job(
                    :lease_seconds,:max_attempts
                )
            """),
                {"lease_seconds": 60, "max_attempts": 3},
            ).mappings().one_or_none()

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("""
                    INSERT INTO users(id,username,username_key,password_hash,created_at)
                    VALUES (:id,:username,:username,'synthetic',1)
                """),
                    {"id": user_id, "username": "queue-recovery-test"},
                )
                connection.execute(
                    sa.text("""
                    INSERT INTO upload_jobs(id,user_id,filename,storage_path,created_at)
                    VALUES (:id,:user_id,'synthetic.mp3',NULL,1)
                """),
                    {"id": job_id, "user_id": user_id},
                )

            with self.engine.connect() as connection:
                with connection.begin():
                    first = claim(connection)
                self.assertIsNotNone(first)

                with connection.begin():
                    self.assertIsNone(claim(connection))

                with connection.begin():
                    connection.execute(
                        sa.text("""
                        UPDATE upload_jobs SET queue_lease_expires_at=0
                        WHERE id=:id
                    """),
                        {"id": job_id},
                    )
                with connection.begin():
                    second = claim(connection)
                self.assertIsNotNone(second)
                self.assertNotEqual(first["lease_token"], second["lease_token"])

                with connection.begin():
                    connection.exec_driver_sql(
                        "SET LOCAL ROLE storage_cleanup_worker"
                    )
                    stale_release = connection.execute(
                        sa.text("""
                        SELECT vervfy_storage.release_upload_job_lease(
                            :job_id,:user_id,:lease_token
                        )
                    """),
                        {
                            "job_id": job_id,
                            "user_id": user_id,
                            "lease_token": first["lease_token"],
                        },
                    ).scalar_one()
                self.assertFalse(stale_release)

                with connection.begin():
                    connection.execute(
                        sa.text("""
                        UPDATE upload_jobs SET queue_lease_expires_at=0
                        WHERE id=:id
                    """),
                        {"id": job_id},
                    )
                with connection.begin():
                    third = claim(connection)
                self.assertIsNotNone(third)
                with connection.begin():
                    attempts = connection.execute(
                        sa.text("SELECT attempts FROM upload_jobs WHERE id=:id"),
                        {"id": job_id},
                    ).scalar_one()
                self.assertEqual(attempts, 3)

                with connection.begin():
                    connection.execute(
                        sa.text("""
                        UPDATE upload_jobs SET queue_lease_expires_at=0
                        WHERE id=:id
                    """),
                        {"id": job_id},
                    )
                with connection.begin():
                    self.assertIsNone(claim(connection))
                with connection.begin():
                    state = connection.execute(
                        sa.text("""
                    SELECT status,attempts,queue_attempts,queue_lease_token
                    FROM upload_jobs WHERE id=:id
                """),
                        {"id": job_id},
                    ).one()
                self.assertEqual(tuple(state[:3]), ("failed", 3, 3))
                self.assertIsNone(state.queue_lease_token)
        finally:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("DELETE FROM upload_jobs WHERE id=:id"), {"id": job_id}
                )
                connection.execute(
                    sa.text("DELETE FROM users WHERE id=:id"), {"id": user_id}
                )

    def test_upload_retry_schedule_blocks_claim_until_backoff_expires(self):
        user_id = "queue-backoff-user"
        job_id = "queue-backoff-job"

        def claim(connection):
            connection.exec_driver_sql("SET LOCAL ROLE storage_cleanup_worker")
            return connection.execute(
                sa.text("""
                SELECT * FROM vervfy_storage.claim_upload_job(
                    :lease_seconds,:max_attempts
                )
            """),
                {"lease_seconds": 60, "max_attempts": 3},
            ).mappings().one_or_none()

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("""
                    INSERT INTO users(id,username,username_key,password_hash,created_at)
                    VALUES (:id,:username,:username,'synthetic',1)
                """),
                    {"id": user_id, "username": "queue-backoff-test"},
                )
                connection.execute(
                    sa.text("""
                    INSERT INTO upload_jobs(id,user_id,filename,storage_path,created_at)
                    VALUES (:id,:user_id,'synthetic.mp3',NULL,1)
                """),
                    {"id": job_id, "user_id": user_id},
                )

            with self.engine.connect() as connection:
                with connection.begin():
                    first = claim(connection)
                self.assertIsNotNone(first)
                with connection.begin():
                    connection.execute(
                        sa.text("""
                        UPDATE upload_jobs SET
                            queue_lease_token=NULL,
                            queue_lease_expires_at=NULL,
                            retry_not_before=
                                EXTRACT(EPOCH FROM clock_timestamp())+3600
                        WHERE id=:id
                    """),
                        {"id": job_id},
                    )
                with connection.begin():
                    self.assertIsNone(claim(connection))
                with connection.begin():
                    connection.execute(
                        sa.text("""
                        UPDATE upload_jobs SET retry_not_before=0
                        WHERE id=:id
                    """),
                        {"id": job_id},
                    )
                with connection.begin():
                    second = claim(connection)
                self.assertIsNotNone(second)
                self.assertNotEqual(first["lease_token"], second["lease_token"])
                with connection.begin():
                    values = connection.execute(
                        sa.text("""
                        SELECT attempts,retry_not_before
                        FROM upload_jobs WHERE id=:id
                    """),
                        {"id": job_id},
                    ).one()
                self.assertEqual(values.attempts, 2)
                self.assertIsNone(values.retry_not_before)
        finally:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("DELETE FROM upload_jobs WHERE id=:id"), {"id": job_id}
                )
                connection.execute(
                    sa.text("DELETE FROM users WHERE id=:id"), {"id": user_id}
                )

    def test_abandoned_upload_reuse_is_tenant_scoped_and_mismatches_are_quarantined(self):
        digest = "a" * 64
        object_id = None
        self.c.execute(
            sa.text("""
            INSERT INTO vervfy_storage.namespaces(
                id,namespace_id,environment,endpoint,bucket,physical_cleanup_enabled
            ) VALUES (
                1,'00000000-0000-4000-8000-000000000051',
                'disposable-test','https://vervfy.invalid','synthetic',false
            )
        """)
        )
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        allocation = self.c.execute(
            sa.text("""
            SELECT * FROM vervfy_storage.reserve_sized_upload_object(
                'audio','mp3',9,:digest,1000
            )
        """),
            {"digest": digest},
        ).one()
        object_id = allocation.object_id
        self.c.execute(
            sa.text("SELECT vervfy_storage.request_cleanup(:id)"),
            {"id": object_id},
        )
        self.c.execute(
            sa.text("""
            SELECT vervfy_storage.advance_upload(:id,:token,'uploading')
        """),
            {"id": object_id, "token": allocation.upload_token},
        )
        self.c.execute(
            sa.text("""
            SELECT vervfy_storage.advance_upload(:id,:token,'hold')
        """),
            {"id": object_id, "token": allocation.upload_token},
        )
        self.sql("RESET ROLE")
        self.c.execute(
            sa.text("""
            UPDATE vervfy_storage.objects SET
                created_at=clock_timestamp()-interval '11 minutes'
            WHERE id=:id
        """),
            {"id": object_id},
        )

        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','b',true)")
        self.assertIsNone(
            self.c.execute(
                sa.text("""
                    SELECT * FROM vervfy_storage.reuse_upload_reservation(
                        'audio','mp3',9,:digest
                    )
                """),
                {"digest": digest},
            ).one_or_none()
        )
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        reused = self.c.execute(
            sa.text("""
                SELECT * FROM vervfy_storage.reuse_upload_reservation(
                    'audio','mp3',9,:digest
                )
            """),
            {"digest": digest},
        ).one()
        self.assertEqual(reused.object_id, object_id)
        self.assertIsNone(
            self.c.execute(
                sa.text("""
                    SELECT * FROM vervfy_storage.reuse_upload_reservation(
                        'audio','mp3',9,:digest
                    )
                """),
                {"digest": digest},
            ).one_or_none()
        )
        self.c.execute(
            sa.text("""
                SELECT vervfy_storage.mark_upload_mismatch(:id,:token)
            """),
            {"id": object_id, "token": reused.upload_token},
        )
        self.sql("RESET ROLE")
        state = self.c.execute(
            sa.text("""
            SELECT state,integrity_state,upload_verified
            FROM vervfy_storage.objects WHERE id=:id
        """),
            {"id": object_id},
        ).one()
        self.assertEqual(tuple(state), ("hold", "mismatch", False))
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        self.assertIsNone(
            self.c.execute(
                sa.text("""
                    SELECT * FROM vervfy_storage.reuse_upload_reservation(
                        'audio','mp3',9,:digest
                    )
                """),
                {"digest": digest},
            ).one_or_none()
        )

    def test_recording_completion_does_not_verify_objects_without_expected_digest(self):
        digest = "a" * 64
        self.c.execute(
            sa.text("""
            INSERT INTO vervfy_storage.namespaces(
                id,namespace_id,environment,endpoint,bucket,physical_cleanup_enabled
            ) VALUES (
                1,'00000000-0000-4000-8000-000000000052',
                'disposable-test','https://vervfy.invalid','synthetic',false
            )
        """)
        )
        self.sql("SELECT set_config('app.current_user_id','a',true)")

        cases = (
            ("uploading", False, None, "unknown"),
            ("ready", True, None, "unknown"),
            ("uploading", False, digest, "verified"),
        )
        for index, (object_state, upload_verified, expected_digest, expected_integrity) in enumerate(cases):
            object_id = uuid.uuid4()
            reservation_token = uuid.uuid4()
            lease_token = uuid.uuid4()
            content_id = f"legacy-digest-case-{index}"
            object_path = f"recordings/{content_id}.mp3"
            self.c.execute(
                sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reservation_token,upload_verified,reserved_bytes,
                    expected_sha256,integrity_state
                ) VALUES (
                    :object_id,1,'a',:path,'audio','managed',:state,
                    :reservation_token,:upload_verified,9,:expected_digest,'unknown'
                )
            """),
                {
                    "object_id": object_id,
                    "path": object_path,
                    "state": object_state,
                    "reservation_token": reservation_token,
                    "upload_verified": upload_verified,
                    "expected_digest": expected_digest,
                },
            )
            self.c.execute(
                sa.text("""
                INSERT INTO vervfy_storage.recording_claims(
                    tenant_id,content_id,title,artist,duration,state,provider_id,
                    object_id,object_path,reservation_token,size_bytes,sha256,
                    content_type,lease_token,lease_expires_at
                ) VALUES (
                    'a',:content_id,'title','artist',1,'uploaded','supabase',
                    :object_id,:path,:reservation_token,9,:digest,'audio/mpeg',
                    :lease_token,clock_timestamp()+interval '10 minutes'
                )
            """),
                {
                    "content_id": content_id,
                    "object_id": object_id,
                    "path": object_path,
                    "reservation_token": reservation_token,
                    "digest": digest,
                    "lease_token": lease_token,
                },
            )

            self.c.execute(
                sa.text(
                    "SELECT vervfy_storage.complete_recording_storage"
                    "(:content_id,:lease_token)"
                ),
                {"content_id": content_id, "lease_token": lease_token},
            )
            result = self.c.execute(
                sa.text("""
                SELECT state,upload_verified,expected_sha256,integrity_state
                FROM vervfy_storage.objects WHERE id=:object_id
            """),
                {"object_id": object_id},
            ).one()
            self.assertEqual(
                tuple(result),
                (
                    "ready",
                    True,
                    expected_digest,
                    expected_integrity,
                ),
            )

    def test_phase5_schema_security_contracts(self):
        from scripts import production_migration as production_runner

        version = self.c.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        self.assertEqual(version, HEAD)

        columns = set(
            self.c.exec_driver_sql("""
                SELECT table_schema||'.'||table_name||'.'||column_name
                FROM information_schema.columns
                WHERE (table_schema='public' AND table_name='upload_jobs'
                       AND column_name='retry_not_before')
                   OR (table_schema='vervfy_storage' AND table_name='objects'
                       AND column_name IN (
                           'expected_sha256','integrity_state',
                           'reconcile_lease_until'
                       ))
            """).scalars()
        )
        self.assertEqual(
            columns,
            {
                "public.upload_jobs.retry_not_before",
                "vervfy_storage.objects.expected_sha256",
                "vervfy_storage.objects.integrity_state",
                "vervfy_storage.objects.reconcile_lease_until",
            },
        )

        indexes = self.c.exec_driver_sql("""
            SELECT index.relname, index_class.indisvalid,
                   pg_catalog.pg_get_indexdef(index_class.indexrelid)
            FROM pg_catalog.pg_index AS index_class
            JOIN pg_catalog.pg_class AS index
              ON index.oid=index_class.indexrelid
            WHERE index.relname IN (
                'ix_upload_jobs_queue_recovery',
                'ix_storage_objects_reconciliation'
            )
        """).all()
        self.assertEqual(len(indexes), 2)
        self.assertTrue(all(row.indisvalid for row in indexes))
        self.assertIn(
            "retry_not_before",
            next(row[2] for row in indexes
                 if row.relname == "ix_upload_jobs_queue_recovery"),
        )
        self.assertIn(
            "expected_sha256",
            next(row[2] for row in indexes
                 if row.relname == "ix_storage_objects_reconciliation"),
        )

        constraints = set(
            self.c.exec_driver_sql("""
                SELECT conname
                FROM pg_catalog.pg_constraint
                WHERE conname IN (
                    'ck_upload_jobs_retry_not_before',
                    'ck_storage_objects_expected_sha256',
                    'ck_storage_objects_integrity_state'
                ) AND convalidated
            """).scalars()
        )
        self.assertEqual(
            constraints,
            {
                "ck_upload_jobs_retry_not_before",
                "ck_storage_objects_expected_sha256",
                "ck_storage_objects_integrity_state",
            },
        )

        rls = self.c.exec_driver_sql("""
            SELECT n.nspname,c.relname,c.relrowsecurity,c.relforcerowsecurity
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
            WHERE (n.nspname='public' AND c.relname='upload_jobs')
               OR (n.nspname='vervfy_storage' AND c.relname='objects')
        """).all()
        self.assertEqual(len(rls), 2)
        self.assertTrue(
            all(row.relrowsecurity and row.relforcerowsecurity for row in rls)
        )

        self.assertTrue(
            self.c.exec_driver_sql("""
                SELECT pg_catalog.has_column_privilege(
                    'vervfy_storage_lifecycle_owner',
                    'public.upload_jobs','retry_not_before','UPDATE'
                ) AND NOT pg_catalog.has_table_privilege(
                    'storage_cleanup_worker','public.upload_jobs',
                    'SELECT,INSERT,UPDATE,DELETE'
                ) AND pg_catalog.has_function_privilege(
                    'storage_cleanup_worker',
                    'vervfy_storage.claim_upload_job(integer,integer)','EXECUTE'
                ) AND NOT pg_catalog.has_function_privilege(
                    'app_runtime',
                    'vervfy_storage.claim_upload_job(integer,integer)','EXECUTE'
                )
            """).scalar_one()
        )

        reconciliation_functions = self.c.exec_driver_sql("""
            SELECT pg_catalog.pg_get_userbyid(p.proowner),
                   p.prosecdef,
                   p.proconfig,
                   pg_catalog.has_function_privilege(
                       'app_runtime',p.oid,'EXECUTE'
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
        """).all()
        self.assertEqual(len(reconciliation_functions), 4)
        self.assertTrue(
            all(
                row[0] == "vervfy_storage_lifecycle_owner"
                and row[1]
                and tuple(row[2] or ()) == ("search_path=pg_catalog, pg_temp",)
                and row[3]
                and not row[4]
                and not row[5]
                for row in reconciliation_functions
            )
        )

        security_snapshot = production_runner._upload_recovery_security_snapshot(
            self.c
        )
        data_snapshot = tuple(
            self.c.exec_driver_sql("""
                SELECT
                    (SELECT count(*) FROM public.upload_jobs),
                    (SELECT count(*) FROM vervfy_storage.objects),
                    (SELECT count(*) FROM vervfy_storage.recording_claims),
                    (SELECT coalesce(sum(reserved_bytes),0)
                     FROM vervfy_storage.objects)
            """).one()
        )
        self.c.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
        self.c.execute(
            sa.text("SELECT vervfy_storage.set_upload_jobs_maintenance(true)")
        )
        self.c.exec_driver_sql("RESET ROLE")
        production_runner._verify_upload_recovery_postflight(
            self.c,
            security_snapshot,
            data_snapshot,
            target_revision="0053_upload_job_worker",
        )
        self.c.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
        self.c.execute(
            sa.text("SELECT vervfy_storage.set_upload_jobs_maintenance(false)")
        )
        self.c.exec_driver_sql("RESET ROLE")

    def test_0051_downgrade_is_rejected_without_changing_database(self):
        before = self.c.exec_driver_sql("""
            SELECT
                (SELECT version_num FROM alembic_version),
                (SELECT count(*) FROM information_schema.columns
                 WHERE table_schema='vervfy_storage' AND table_name='objects'
                   AND column_name IN (
                       'expected_sha256','integrity_state',
                       'reconcile_lease_until'
                   ))
        """).one()
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.migration_url,
                "MIGRATION_DATABASE_URL": self.migration_url,
            },
        ), self.assertRaisesRegex(RuntimeError, "forward-only"):
            command.downgrade(
                Config(str(ROOT / "alembic.ini")),
                "0050_upload_retry_backoff",
            )
        after = self.c.exec_driver_sql("""
            SELECT
                (SELECT version_num FROM alembic_version),
                (SELECT count(*) FROM information_schema.columns
                 WHERE table_schema='vervfy_storage' AND table_name='objects'
                   AND column_name IN (
                       'expected_sha256','integrity_state',
                       'reconcile_lease_until'
                   ))
        """).one()
        self.assertEqual(after, before)

    def test_0053_upload_job_access_is_function_only_and_fenced_by_tenant_and_lease(self):
        from sqlalchemy import text

        self.c.execute(
            text("""
                INSERT INTO vervfy_storage.namespaces(
                    id,namespace_id,environment,endpoint,bucket,physical_cleanup_enabled
                ) VALUES (
                    1,:namespace_id,'disposable-test',
                    'https://vervfy.invalid','synthetic',false
                )
            """),
            {"namespace_id": str(uuid.uuid4())},
        )

        def create_job(job_id, created_at, digest):
            self.sql("SET LOCAL ROLE app_runtime")
            self.sql("SELECT set_config('app.current_user_id','a',true)")
            allocation = self.c.execute(
                text("""
                    SELECT * FROM vervfy_storage.reserve_sized_upload_object(
                        'staged-audio','mp3',9,:digest,1000000
                    )
                """),
                {"digest": digest},
            ).one()
            self.c.execute(
                text("""
                    SELECT vervfy_storage.advance_upload(:object_id,:token,'uploading')
                """),
                {"object_id": allocation.object_id, "token": allocation.upload_token},
            )
            self.c.execute(
                text("""
                    SELECT vervfy_storage.advance_upload(:object_id,:token,'ready')
                """),
                {"object_id": allocation.object_id, "token": allocation.upload_token},
            )
            self.c.execute(
                text("""
                    SELECT vervfy_storage.create_upload_job(
                        :job_id,:filename,:path,:created_at
                    )
                """),
                {
                    "job_id": job_id,
                    "filename": f"{job_id}.mp3",
                    "path": allocation.object_path,
                    "created_at": created_at,
                },
            )
            self.sql("RESET ROLE")
            return allocation.object_path

        first_path = create_job("job0052a", 10, "a" * 64)
        create_job("job0052b", 20, "b" * 64)
        create_job("job0052c", 30, "c" * 64)
        media_version = self.c.execute(
            text("SELECT media_version FROM tracks WHERE id='embedded'")
        ).scalar_one()
        self.c.execute(
            text("""
                UPDATE public.upload_jobs SET
                    status='completed',track_id='embedded',storage_path=NULL,
                    cover_data=decode('010203','hex'),processing_token=:media_version
                WHERE id='job0052c'
            """),
            {"media_version": media_version},
        )

        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        status = self.c.execute(
            text("""
                SELECT * FROM vervfy_storage.get_upload_job_status('job0052a')
            """)
        ).mappings().one()
        self.assertEqual((status["id"], status["status"]), ("job0052a", "pending"))

        self.sql("SELECT set_config('app.current_user_id','b',true)")
        self.assertIsNone(
            self.c.execute(
                text("""
                    SELECT * FROM vervfy_storage.get_upload_job_status('job0052a')
                """)
            ).mappings().first()
        )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.execute(
                text("""
                        SELECT vervfy_storage.create_upload_job(
                            'job0052x','foreign.mp3',:path,40
                        )
                    """),
                {"path": first_path},
            )

        self.sql("SELECT set_config('app.current_user_id','a',true)")
        for statement in (
            "SELECT id FROM public.upload_jobs WHERE id='job0052a'",
            """
                INSERT INTO public.upload_jobs(
                    id,user_id,filename,storage_path,created_at
                ) VALUES ('job0052x','a','direct.mp3',:path,40)
            """,
            "UPDATE public.upload_jobs SET retry_not_before=0 WHERE id='job0052a'",
        ):
            with self.assertRaises(DBAPIError), self.c.begin_nested():
                self.c.execute(text(statement), {"path": first_path})

        self.assertFalse(
            self.c.execute(
                text("""
                    SELECT pg_catalog.has_table_privilege(
                        'app_runtime','public.upload_jobs',
                        'SELECT,INSERT,UPDATE,DELETE'
                    ) OR pg_catalog.has_any_column_privilege(
                        'app_runtime','public.upload_jobs','SELECT,INSERT,UPDATE'
                    )
                """)
            ).scalar_one()
        )

        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.execute(
                text("""
                        SELECT * FROM vervfy_storage.claim_upload_job(90,3)
                    """)
            )
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE storage_cleanup_worker")

        def claim_next():
            return self.c.execute(
                text("""
                    SELECT job_id,user_id,lease_token,processing_token,status
                    FROM vervfy_storage.claim_upload_job(90,3)
                """)
            ).mappings().one()

        first_claim = claim_next()
        self.assertEqual(first_claim["job_id"], "job0052a")
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.execute(
                text("""
                    SELECT * FROM vervfy_storage.get_claimed_upload_job(
                        :job_id,:user_id,:lease_token,:processing_token,:status
                    )
                """),
                first_claim,
            )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.execute(
                text("SELECT id FROM public.upload_jobs WHERE id='job0052a'")
            )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.execute(
                text("UPDATE public.upload_jobs SET status='failed' WHERE id='job0052a'")
            )
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.execute(
                text("""
                        SELECT * FROM vervfy_storage.get_upload_job_status('job0052a')
                    """)
            )

        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        self.assertTrue(
            self.c.execute(
                text("""
                    SELECT count(*)=1
                    FROM vervfy_storage.get_claimed_upload_job(
                        :job_id,:user_id,:lease_token,:processing_token,:status
                    )
                """),
                first_claim,
            ).scalar_one()
        )
        self.assertTrue(
            self.c.execute(
                text("""
                    SELECT vervfy_storage.validate_upload_job_claim(
                        :job_id,:user_id,:lease_token,:processing_token
                    )
                """),
                first_claim,
            ).scalar_one()
        )
        self.assertTrue(
            self.c.execute(
                text("""
                    SELECT vervfy_storage.complete_upload_job(
                        :job_id,:user_id,:lease_token,:processing_token,
                        'embedded',NULL
                    )
                """),
                first_claim,
            ).scalar_one()
        )
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE storage_cleanup_worker")
        self.assertTrue(
            self.c.execute(
                text("""
                    SELECT vervfy_storage.release_upload_job_lease(
                        :job_id,:user_id,:lease_token
                    )
                """),
                first_claim,
            ).scalar_one()
        )

        retry_claim = claim_next()
        self.assertEqual(retry_claim["job_id"], "job0052b")
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        self.assertEqual(
            self.c.execute(
                text("""
                    SELECT vervfy_storage.record_upload_job_failure(
                        :job_id,:user_id,:lease_token,:processing_token,3
                    )
                """),
                retry_claim,
            ).scalar_one(),
            "retry",
        )

        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE storage_cleanup_worker")
        artwork_claim = claim_next()
        self.assertEqual(artwork_claim["job_id"], "job0052c")
        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE app_runtime")
        self.sql("SELECT set_config('app.current_user_id','a',true)")
        artwork = self.c.execute(
            text("""
                SELECT * FROM vervfy_storage.get_claimed_upload_job(
                    :job_id,:user_id,:lease_token,:processing_token,:status
                )
            """),
            artwork_claim,
        ).mappings().one()
        self.assertEqual(artwork["filename"], "job0052c.mp3")
        self.assertEqual(artwork["track_id"], "embedded")
        self.assertEqual(bytes(artwork["cover_data"]), b"\x01\x02\x03")
        self.assertIsNone(artwork["retry_not_before"])
        self.assertTrue(
            self.c.execute(
                text("""
                    SELECT vervfy_storage.set_upload_job_artwork_error(
                        :job_id,:user_id,:lease_token,:processing_token,
                        :track_id,'decode_failed'
                    )
                """),
                {**artwork_claim, "track_id": "embedded"},
            ).scalar_one()
        )
        self.assertTrue(
            self.c.execute(
                text("""
                    SELECT vervfy_storage.finish_upload_job_artwork(
                        :job_id,:user_id,:lease_token,:processing_token,
                        :track_id,:cover_data
                    )
                """),
                {
                    **artwork_claim,
                    "track_id": "embedded",
                    "cover_data": bytes(artwork["cover_data"]),
                },
            ).scalar_one()
        )

        self.sql("RESET ROLE")
        self.sql("SET LOCAL ROLE migration_owner")
        retry = self.c.execute(
            text("""
                SELECT status,retry_not_before
                FROM public.upload_jobs WHERE id='job0052b'
            """)
        ).one()
        self.assertEqual(retry.status, "processing")
        self.assertIsNotNone(retry.retry_not_before)

    def test_0052_downgrade_is_forward_only(self):
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.migration_url,
                "MIGRATION_DATABASE_URL": self.migration_url,
            },
        ), self.assertRaisesRegex(RuntimeError, "forward-only"):
            command.downgrade(
                Config(str(ROOT / "alembic.ini")),
                "0051_supabase_upload_recon",
            )


class RetryBackoffDowngradePostgresTests(unittest.TestCase):
    migration_target = "0050_upload_retry_backoff"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_0050_pre_0051_replaced_function_privileges_are_exact(self):
        signatures = (
            "vervfy_storage.advance_upload(uuid,uuid,text)",
            "vervfy_storage.complete_recording_storage(text,uuid)",
        )
        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            rows = connection.execute(
                sa.text("""
                    SELECT pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                           function.prosecdef AS security_definer,
                           function.proconfig,
                           COALESCE(bool_or(
                               acl.grantee=0 AND acl.privilege_type='EXECUTE'
                           ),false) AS public_execute,
                           array_agg(DISTINCT role.rolname ORDER BY role.rolname)
                               FILTER (
                                   WHERE NOT role.rolsuper
                                     AND pg_catalog.has_function_privilege(
                                         role.oid,function.oid,'EXECUTE'
                                     )
                               ) AS effective_roles
                    FROM unnest(CAST(:signatures AS regprocedure[]))
                         AS wanted(signature)
                    JOIN pg_catalog.pg_proc AS function
                      ON function.oid=wanted.signature
                    CROSS JOIN pg_catalog.pg_roles AS role
                    LEFT JOIN LATERAL pg_catalog.aclexplode(
                        COALESCE(
                            function.proacl,
                            pg_catalog.acldefault('f'::"char",function.proowner)
                        )
                    ) AS acl ON true
                    GROUP BY function.oid
                """),
                {"signatures": list(signatures)},
            ).mappings().all()

            self.assertEqual(len(rows), len(signatures))
            for row in rows:
                self.assertEqual(row["owner"], "vervfy_storage_lifecycle_owner")
                self.assertTrue(row["security_definer"])
                self.assertEqual(
                    tuple(row["proconfig"] or ()),
                    ("search_path=pg_catalog, pg_temp",),
                )
                self.assertFalse(row["public_execute"])
                self.assertEqual(
                    sorted(row["effective_roles"]),
                    ["app_runtime", "vervfy_storage_lifecycle_owner"],
                )

    def test_0050_downgrade_is_rejected_without_changing_database(self):
        before = self.engine.connect()
        self.addCleanup(before.close)
        version = before.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        self.assertEqual(version, "0050_upload_retry_backoff")
        self.assertTrue(
            before.exec_driver_sql("""
                SELECT EXISTS(
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema='public' AND table_name='upload_jobs'
                      AND column_name='retry_not_before'
                )
            """).scalar_one()
        )

        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.migration_url,
                "MIGRATION_DATABASE_URL": self.migration_url,
            },
        ), self.assertRaisesRegex(RuntimeError, "forward-only"):
            command.downgrade(
                Config(str(ROOT / "alembic.ini")),
                "0049_upload_queue_reconciliation",
            )

        with self.engine.connect() as connection:
            self.assertEqual(
                connection.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one(),
                "0050_upload_retry_backoff",
            )
            self.assertTrue(
                connection.exec_driver_sql("""
                    SELECT EXISTS(
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema='public' AND table_name='upload_jobs'
                          AND column_name='retry_not_before'
                    )
                """).scalar_one()
            )

    def test_0051_removes_runtime_grant_option_and_unintended_grantees(self):
        signatures = (
            "vervfy_storage.advance_upload(uuid,uuid,text)",
            "vervfy_storage.complete_recording_storage(text,uuid)",
        )
        role = "upload_acl_intruder_0051"
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            for signature in signatures:
                connection.exec_driver_sql(
                    f"GRANT EXECUTE ON FUNCTION {signature} "
                    "TO app_runtime WITH GRANT OPTION"
                )
                connection.exec_driver_sql(
                    f"GRANT EXECUTE ON FUNCTION {signature} "
                    f"TO {role} WITH GRANT OPTION"
                )

        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.migration_url,
                "MIGRATION_DATABASE_URL": self.migration_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0051_supabase_upload_recon",
            )

        verifier = migration("0051_supabase_upload_reconciliation.py")
        with self.engine.connect() as connection, connection.begin():
            verifier._validate_replaced_function_acls(connection)
            rows = connection.execute(
                sa.text("""
                    SELECT signature::regprocedure::text AS signature,
                           COALESCE(role.rolname,'PUBLIC') AS grantee,
                           acl.privilege_type,
                           acl.is_grantable
                    FROM unnest(CAST(:signatures AS regprocedure[]))
                         AS wanted(signature)
                    JOIN pg_catalog.pg_proc AS function
                      ON function.oid=signature
                    CROSS JOIN LATERAL pg_catalog.aclexplode(
                        COALESCE(
                            function.proacl,
                            pg_catalog.acldefault('f'::"char",function.proowner)
                        )
                    ) AS acl
                    LEFT JOIN pg_catalog.pg_roles AS role ON role.oid=acl.grantee
                    WHERE acl.grantee IS DISTINCT FROM function.proowner
                """),
                {"signatures": list(signatures)},
            ).all()
            self.assertEqual(
                {
                    (row.signature, row.grantee, row.privilege_type, row.is_grantable)
                    for row in rows
                },
                {
                    (signature, "app_runtime", "EXECUTE", False)
                    for signature in signatures
                },
            )
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f"DROP ROLE {role}")


class UploadJob0053AclMigrationTests(unittest.TestCase):
    migration_target = "0052_upload_job_access"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_0053_removes_grant_options_and_unexpected_processing_grantees(self):
        from scripts.upload_job_security import (
            UPLOAD_JOB_PROCESSING_SIGNATURES,
            verify_upload_job_processing_acl,
            verify_upload_job_writer_gate,
        )

        role = "upload_acl_intruder_0053"
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            for signature in UPLOAD_JOB_PROCESSING_SIGNATURES:
                connection.exec_driver_sql(
                    f"GRANT EXECUTE ON FUNCTION {signature} "
                    "TO app_runtime WITH GRANT OPTION"
                )
                connection.exec_driver_sql(
                    f"GRANT EXECUTE ON FUNCTION {signature} "
                    f"TO {role} WITH GRANT OPTION"
                )

        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.migration_url,
                "MIGRATION_DATABASE_URL": self.migration_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0053_upload_job_worker",
            )

        with self.engine.begin() as connection:
            verify_upload_job_processing_acl(connection, worker_execute=False)
            verify_upload_job_writer_gate(connection, maintenance_active=True)
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "SELECT vervfy_storage.set_upload_jobs_maintenance(false)"
            )
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f"DROP ROLE {role}")


class UploadRecoveryProductionPreflightTests(unittest.TestCase):
    migration_target = "0049_upload_queue_reconciliation"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_exact_0049_acl_inventory_passes_new_0051_preflight(self):
        from scripts import production_migration

        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            production_migration._check_upload_recovery_preflight(connection)

    def test_0048_acl_and_0049_queue_postflight_checks_match_disposable_database(self):
        from scripts import production_migration

        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            production_migration._check_cover_cache_reader_acl(
                connection, "migration_owner"
            )
            security = production_migration._upload_queue_security_snapshot(
                connection
            )
            expected_security = (
                security[0],
                tuple(
                    policy
                    for policy in security[1]
                    if policy[0] not in {
                        "upload_jobs_reconciliation",
                        "upload_jobs_reconciliation_select",
                    }
                ),
            )
            inventory = production_migration._upload_job_inventory(connection)
            production_migration._verify_upload_queue_postflight(
                connection, expected_security, inventory
            )

    def test_upload_job_inventory_counts_across_tenants_without_bypassing_rls(self):
        from scripts import production_migration

        jobs = (
            ("inventory-pending", "a", "pending", 1, None),
            ("inventory-processing", "b", "processing", 1, None),
            ("inventory-at-limit", "a", "pending", 3, None),
            ("inventory-artwork", "b", "completed", 0, b"x"),
        )
        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            before = production_migration._upload_job_inventory(connection)

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("""
                        INSERT INTO public.upload_jobs(
                            id,user_id,filename,storage_path,status,attempts,
                            cover_data,created_at
                        ) VALUES (
                            :id,:user_id,'synthetic.mp3',:storage_path,
                            :status,:attempts,:cover_data,1
                        )
                    """),
                    [
                        {
                            "id": job_id,
                            "user_id": user_id,
                            "storage_path": None,
                            "status": status,
                            "attempts": attempts,
                            "cover_data": cover_data,
                        }
                        for job_id, user_id, status, attempts, cover_data in jobs
                    ],
                )
            with self.engine.connect() as connection, connection.begin():
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
                after = production_migration._upload_job_inventory(connection)

            self.assertEqual(after["total"] - before["total"], 4)
            self.assertEqual(
                after["recoverable_pending"] - before["recoverable_pending"], 1
            )
            self.assertEqual(
                after["recoverable_processing"]
                - before["recoverable_processing"],
                1,
            )
            self.assertEqual(
                after["upload_at_limit"] - before["upload_at_limit"], 1
            )
            self.assertEqual(
                after["recoverable_artwork"]
                - before["recoverable_artwork"],
                1,
            )
        finally:
            with self.engine.begin() as connection:
                connection.execute(
                    sa.text("""
                        DELETE FROM public.upload_jobs
                        WHERE id IN (
                            'inventory-pending','inventory-processing',
                            'inventory-at-limit','inventory-artwork'
                        )
                    """)
                )


class UploadAccessProductionPreflightTests(unittest.TestCase):
    migration_target = "0051_supabase_upload_recon"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_exact_0051_acl_inventory_passes_0052_preflight(self):
        from scripts import production_migration

        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            production_migration._check_upload_access_preflight(connection)

    def test_0051_replaced_routines_have_exact_runtime_execution(self):
        signatures = (
            "vervfy_storage.advance_upload(uuid,uuid,text)",
            "vervfy_storage.complete_recording_storage(text,uuid)",
        )
        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            rows = connection.execute(
                sa.text("""
                    SELECT pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                           function.prosecdef AS security_definer,
                           function.proconfig,
                           COALESCE(bool_or(
                               acl.grantee=0 AND acl.privilege_type='EXECUTE'
                           ),false) AS public_execute,
                           array_agg(DISTINCT role.rolname ORDER BY role.rolname)
                               FILTER (
                                   WHERE NOT role.rolsuper
                                     AND pg_catalog.has_function_privilege(
                                         role.oid,function.oid,'EXECUTE'
                                     )
                               ) AS effective_roles
                    FROM unnest(CAST(:signatures AS regprocedure[]))
                         AS wanted(signature)
                    JOIN pg_catalog.pg_proc AS function
                      ON function.oid=wanted.signature
                    CROSS JOIN pg_catalog.pg_roles AS role
                    LEFT JOIN LATERAL pg_catalog.aclexplode(
                        COALESCE(
                            function.proacl,
                            pg_catalog.acldefault('f'::"char",function.proowner)
                        )
                    ) AS acl ON true
                    GROUP BY function.oid
                """),
                {"signatures": list(signatures)},
            ).mappings().all()

            self.assertEqual(len(rows), len(signatures))
            for row in rows:
                self.assertEqual(row["owner"], "vervfy_storage_lifecycle_owner")
                self.assertTrue(row["security_definer"])
                self.assertEqual(
                    tuple(row["proconfig"] or ()),
                    ("search_path=pg_catalog, pg_temp",),
                )
                self.assertFalse(row["public_execute"])
                self.assertEqual(
                    sorted(row["effective_roles"]),
                    ["app_runtime", "vervfy_storage_lifecycle_owner"],
                )

            from scripts import storage_production_migration

            storage_production_migration._check_storage_acl_inventory(
                connection,
                owner="vervfy_storage_lifecycle_owner",
                executor="vervfy_storage_cleanup",
                worker="storage_cleanup_worker",
            )


class UploadJob0053PrivilegeTests(unittest.TestCase):
    """Verify the least-privilege upload-job grants introduced by 0053."""

    migration_target = "0053_upload_job_worker"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    PROCESSING_FUNCTIONS = (
        "vervfy_storage.get_claimed_upload_job(text,text,uuid,uuid,text)",
        "vervfy_storage.validate_upload_job_claim(text,text,uuid,uuid)",
        "vervfy_storage.complete_upload_job(text,text,uuid,uuid,text,uuid)",
        "vervfy_storage.set_upload_job_artwork_error(text,text,uuid,uuid,text,text)",
        "vervfy_storage.finish_upload_job_artwork(text,text,uuid,uuid,text,bytea)",
        "vervfy_storage.record_upload_job_failure(text,text,uuid,uuid,integer)",
    )

    LEASE_FUNCTIONS = (
        "vervfy_storage.claim_upload_job(integer,integer)",
        "vervfy_storage.renew_upload_job_lease(text,text,uuid,integer)",
        "vervfy_storage.release_upload_job_lease(text,text,uuid)",
    )

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def setUp(self):
        self.c = self.engine.connect()
        self.addCleanup(self.c.close)
        self.tx = self.c.begin()
        self.addCleanup(self.tx.rollback)

    def has_execute(self, role, signature):
        return self.c.execute(
            sa.text("""
                SELECT pg_catalog.has_function_privilege(
                    :role, CAST(:signature AS regprocedure), 'EXECUTE'
                )
            """),
            {"role": role, "signature": signature},
        ).scalar_one()

    def test_0053_processing_functions_are_app_runtime_only(self):
        for signature in self.PROCESSING_FUNCTIONS:
            with self.subTest(function=signature):
                self.assertTrue(
                    self.has_execute("app_runtime", signature),
                    f"app_runtime must retain EXECUTE on {signature}",
                )
                self.assertFalse(
                    self.has_execute("storage_cleanup_worker", signature),
                    f"worker must not execute {signature}",
                )
                self.assertFalse(
                    self.has_execute("vervfy_storage_cleanup", signature),
                    f"cleanup executor must not execute {signature}",
                )

    def test_0053_worker_retains_lease_function_access(self):
        for signature in self.LEASE_FUNCTIONS:
            with self.subTest(function=signature):
                self.assertTrue(
                    self.has_execute("storage_cleanup_worker", signature),
                    f"worker must retain EXECUTE on {signature}",
                )

    def test_0053_runtime_and_worker_have_no_direct_upload_job_access(self):
        for role in ("app_runtime", "storage_cleanup_worker"):
            with self.subTest(role=role):
                direct_access = self.c.execute(
                    sa.text("""
                        SELECT
                            pg_catalog.has_table_privilege(
                                :role, 'public.upload_jobs',
                                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                            )
                            OR pg_catalog.has_any_column_privilege(
                                :role, 'public.upload_jobs',
                                'SELECT,INSERT,UPDATE,REFERENCES'
                            )
                    """),
                    {"role": role},
                ).scalar_one()
                self.assertFalse(
                    direct_access,
                    f"{role} must not have direct upload_jobs access",
                )

    def test_0053_database_is_at_expected_revision(self):
        revision = self.c.execute(
            sa.text("SELECT version_num FROM alembic_version")
        ).scalar_one()
        self.assertEqual(revision, self.migration_target)

    def test_incoming_set_only_inherit_only_and_nested_memberships_are_rejected(self):
        from scripts.upload_job_security import verify_upload_job_role_memberships

        cases = (
            (
                "upload_set_member",
                "app_runtime",
                "WITH ADMIN FALSE, INHERIT FALSE, SET TRUE",
            ),
            (
                "upload_inherit_member",
                "app_runtime",
                "WITH ADMIN FALSE, INHERIT TRUE, SET FALSE",
            ),
            (
                "upload_unexpected_member",
                "storage_cleanup_worker",
                "WITH ADMIN FALSE, INHERIT FALSE, SET FALSE",
            ),
            (
                "upload_worker_set_member",
                "storage_cleanup_worker",
                "WITH ADMIN FALSE, INHERIT FALSE, SET TRUE",
            ),
        )
        for member, target, options in cases:
            with self.subTest(member=member):
                with self.engine.connect() as connection:
                    transaction = connection.begin()
                    savepoint = connection.begin_nested()
                    connection.exec_driver_sql(
                        f"CREATE ROLE {member} LOGIN NOINHERIT"
                    )
                    connection.exec_driver_sql(
                        f"GRANT {target} TO {member} {options}"
                    )
                    with self.assertRaisesRegex(
                        RuntimeError, "incoming upload-job capability"
                    ):
                        verify_upload_job_role_memberships(connection)
                    savepoint.rollback()
                    transaction.rollback()

        with self.engine.connect() as connection:
            transaction = connection.begin()
            savepoint = connection.begin_nested()
            connection.exec_driver_sql(
                "CREATE ROLE upload_nested_group NOLOGIN NOINHERIT"
            )
            connection.exec_driver_sql(
                "CREATE ROLE upload_nested_login LOGIN NOINHERIT"
            )
            connection.exec_driver_sql("""
                GRANT app_runtime TO upload_nested_group
                WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql("""
                GRANT upload_nested_group TO upload_nested_login
                WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            self.assertTrue(
                connection.exec_driver_sql("""
                    SELECT pg_catalog.pg_has_role(
                        'upload_nested_login','app_runtime','SET'
                    )
                """).scalar_one()
            )
            with self.assertRaisesRegex(
                RuntimeError, "incoming upload-job capability"
            ):
                verify_upload_job_role_memberships(connection)
            savepoint.rollback()
            transaction.rollback()

        with self.engine.connect() as connection:
            transaction = connection.begin()
            savepoint = connection.begin_nested()
            connection.exec_driver_sql(
                "CREATE ROLE upload_nested_inherit_group NOLOGIN NOINHERIT"
            )
            connection.exec_driver_sql(
                "CREATE ROLE upload_nested_inherit_login LOGIN NOINHERIT"
            )
            connection.exec_driver_sql("""
                GRANT app_runtime TO upload_nested_inherit_group
                WITH ADMIN FALSE, INHERIT TRUE, SET FALSE
            """)
            connection.exec_driver_sql("""
                GRANT upload_nested_inherit_group TO upload_nested_inherit_login
                WITH ADMIN FALSE, INHERIT TRUE, SET FALSE
            """)
            self.assertTrue(
                connection.exec_driver_sql("""
                    SELECT pg_catalog.pg_has_role(
                        'upload_nested_inherit_login','app_runtime','USAGE'
                    )
                """).scalar_one()
            )
            with self.assertRaisesRegex(
                RuntimeError, "incoming upload-job capability"
            ):
                verify_upload_job_role_memberships(connection)
            savepoint.rollback()
            transaction.rollback()

    def test_exact_provider_edges_are_allowed_but_do_not_confer_access(self):
        from scripts import production_migration, storage_production_migration
        from scripts.upload_job_security import verify_upload_job_role_memberships

        with self.engine.connect() as connection:
            transaction = connection.begin()
            savepoint = connection.begin_nested()
            baseline = connection.exec_driver_sql("""
                SELECT
                    pg_catalog.has_table_privilege(
                        'postgres','public.upload_jobs',
                        'SELECT,INSERT,UPDATE,DELETE'
                    ),
                    pg_catalog.has_function_privilege(
                        'postgres',
                        'vervfy_storage.claim_upload_job(integer,integer)',
                        'EXECUTE'
                    ),
                    pg_catalog.has_function_privilege(
                        'postgres',
                        'vervfy_storage.get_claimed_upload_job(text,text,uuid,uuid,text)',
                        'EXECUTE'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','app_runtime','USAGE'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','app_runtime','SET'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','storage_cleanup_worker','USAGE'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','storage_cleanup_worker','SET'
                    )
            """).one()
            connection.exec_driver_sql("""
                DELETE FROM pg_catalog.pg_auth_members
                WHERE roleid IN (
                    'app_runtime'::regrole,
                    'storage_cleanup_worker'::regrole
                )
                  AND member='postgres'::regrole
            """)
            for role in ("app_runtime", "storage_cleanup_worker"):
                connection.exec_driver_sql(
                    f"GRANT {role} TO postgres "
                    "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
                )
            edges = connection.exec_driver_sql("""
                SELECT target.rolname,grantor.rolname,
                       membership.admin_option,
                       membership.inherit_option,
                       membership.set_option
                FROM pg_catalog.pg_auth_members AS membership
                JOIN pg_catalog.pg_roles AS target
                  ON target.oid=membership.roleid
                JOIN pg_catalog.pg_roles AS grantor
                  ON grantor.oid=membership.grantor
                WHERE membership.roleid IN (
                    'app_runtime'::regrole,
                    'storage_cleanup_worker'::regrole
                )
                  AND membership.member='postgres'::regrole
                ORDER BY target.rolname
            """).all()
            self.assertEqual(
                [tuple(edge) for edge in edges],
                [
                    ("app_runtime", "supabase_admin", True, False, False),
                    (
                        "storage_cleanup_worker",
                        "supabase_admin",
                        True,
                        False,
                        False,
                    ),
                ],
            )
            verify_upload_job_role_memberships(connection)
            production_migration._check_upload_job_processing_privileges(
                connection, worker_execute=False
            )
            storage_production_migration._check_storage_acl_inventory(
                connection,
                owner="vervfy_storage_lifecycle_owner",
                executor="vervfy_storage_cleanup",
                worker="storage_cleanup_worker",
            )
            after = connection.exec_driver_sql("""
                SELECT
                    pg_catalog.has_table_privilege(
                        'postgres','public.upload_jobs',
                        'SELECT,INSERT,UPDATE,DELETE'
                    ),
                    pg_catalog.has_function_privilege(
                        'postgres',
                        'vervfy_storage.claim_upload_job(integer,integer)',
                        'EXECUTE'
                    ),
                    pg_catalog.has_function_privilege(
                        'postgres',
                        'vervfy_storage.get_claimed_upload_job(text,text,uuid,uuid,text)',
                        'EXECUTE'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','app_runtime','USAGE'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','app_runtime','SET'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','storage_cleanup_worker','USAGE'
                    ),
                    pg_catalog.pg_has_role(
                        'postgres','storage_cleanup_worker','SET'
                    )
            """).one()
            self.assertEqual(tuple(after), tuple(baseline))
            self.assertEqual(
                tuple(after)[2:], (False, False, False, False, False)
            )
            savepoint.rollback()
            transaction.rollback()

    def test_provider_edges_reject_changed_options_or_grantors(self):
        from scripts import production_migration, storage_production_migration
        from scripts.production_migration import MigrationBlocked
        from scripts.upload_job_security import verify_upload_job_role_memberships

        for role in ("app_runtime", "storage_cleanup_worker"):
            changes = (
                ("admin_option", False, "ADMIN"),
                ("inherit_option", True, "INHERIT"),
                ("set_option", True, "SET"),
                ("grantor", "postgres", "grantor"),
            )
            for column, value, label in changes:
                with self.subTest(role=role, change=label):
                    with self.engine.connect() as connection:
                        transaction = connection.begin()
                        savepoint = connection.begin_nested()
                        connection.exec_driver_sql(
                            "DELETE FROM pg_catalog.pg_auth_members "
                            f"WHERE roleid='{role}'::regrole "
                            "AND member='postgres'::regrole"
                        )
                        connection.exec_driver_sql(
                            f"GRANT {role} TO postgres "
                            "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
                        )
                        if column == "grantor":
                            connection.execute(
                                sa.text("""
                                    UPDATE pg_catalog.pg_auth_members
                                    SET grantor='postgres'::regrole
                                    WHERE roleid=CAST(:role AS regrole)
                                      AND member='postgres'::regrole
                                      AND grantor='supabase_admin'::regrole
                                """),
                                {"role": role},
                            )
                        else:
                            connection.execute(
                                sa.text(f"""
                                    UPDATE pg_catalog.pg_auth_members
                                    SET {column}=:value
                                    WHERE roleid=CAST(:role AS regrole)
                                      AND member='postgres'::regrole
                                      AND grantor='supabase_admin'::regrole
                                """),
                                {"role": role, "value": value},
                            )
                        with self.assertRaisesRegex(
                            RuntimeError, "incoming upload-job capability"
                        ):
                            verify_upload_job_role_memberships(connection)
                        with self.assertRaises(MigrationBlocked):
                            production_migration._check_upload_job_processing_privileges(
                                connection, worker_execute=False
                            )
                        with self.assertRaises(RuntimeError):
                            storage_production_migration._check_storage_acl_inventory(
                                connection,
                                owner="vervfy_storage_lifecycle_owner",
                                executor="vervfy_storage_cleanup",
                                worker="storage_cleanup_worker",
                            )
                        savepoint.rollback()
                        transaction.rollback()

    def test_provider_admin_edge_cannot_leave_an_unexpected_role_path(self):
        from scripts import production_migration, storage_production_migration
        from scripts.production_migration import MigrationBlocked
        from scripts.upload_job_security import verify_upload_job_role_memberships

        with self.engine.connect() as connection:
            transaction = connection.begin()
            savepoint = connection.begin_nested()
            connection.exec_driver_sql("""
                DELETE FROM pg_catalog.pg_auth_members
                WHERE roleid='storage_cleanup_worker'::regrole
                  AND member='postgres'::regrole
            """)
            connection.exec_driver_sql("""
                GRANT storage_cleanup_worker TO postgres
                WITH ADMIN TRUE, INHERIT FALSE, SET FALSE
            """)
            connection.exec_driver_sql(
                "CREATE ROLE upload_edge_intruder LOGIN NOINHERIT"
            )
            connection.exec_driver_sql("SET LOCAL ROLE postgres")
            connection.exec_driver_sql("""
                GRANT storage_cleanup_worker TO upload_edge_intruder
                WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql("RESET ROLE")
            self.assertTrue(
                connection.exec_driver_sql("""
                    SELECT pg_catalog.pg_has_role(
                        'upload_edge_intruder',
                        'storage_cleanup_worker',
                        'SET'
                    )
                """).scalar_one()
            )
            with self.assertRaisesRegex(
                RuntimeError, "incoming upload-job capability"
            ):
                verify_upload_job_role_memberships(connection)
            with self.assertRaisesRegex(
                MigrationBlocked, "incoming upload-job capability"
            ):
                production_migration._check_upload_job_processing_privileges(
                    connection, worker_execute=False
                )
            with self.assertRaisesRegex(
                RuntimeError, "incoming upload-job capability"
            ):
                storage_production_migration._check_storage_acl_inventory(
                    connection,
                    owner="vervfy_storage_lifecycle_owner",
                    executor="vervfy_storage_cleanup",
                    worker="storage_cleanup_worker",
                )
            savepoint.rollback()
            transaction.rollback()

    def test_acl_inventory_rejects_unknown_grantee_and_grant_option(self):
        from scripts import production_migration, storage_production_migration
        from scripts.production_migration import MigrationBlocked
        from scripts.upload_job_security import (
            UPLOAD_JOB_PROCESSING_SIGNATURES,
        )

        signature = UPLOAD_JOB_PROCESSING_SIGNATURES[0]
        for grantee, grant_option in (
            ("upload_processing_intruder", False),
            ("app_runtime", True),
        ):
            with self.subTest(grantee=grantee, grant_option=grant_option):
                savepoint = self.c.begin_nested()
                if grantee != "app_runtime":
                    self.c.exec_driver_sql(
                        f"CREATE ROLE {grantee} NOLOGIN"
                    )
                self.c.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                option = " WITH GRANT OPTION" if grant_option else ""
                self.c.exec_driver_sql(
                    f"GRANT EXECUTE ON FUNCTION {signature} "
                    f"TO {grantee}{option}"
                )
                self.c.exec_driver_sql("RESET ROLE")

                with self.assertRaisesRegex(
                    MigrationBlocked, "ACLs are not exact"
                ):
                    production_migration._check_upload_job_processing_privileges(
                        self.c, worker_execute=False
                    )
                with self.assertRaisesRegex(RuntimeError, "security inventory"):
                    storage_production_migration._check_storage_acl_inventory(
                        self.c,
                        owner="vervfy_storage_lifecycle_owner",
                        executor="vervfy_storage_cleanup",
                        worker="storage_cleanup_worker",
                    )
                savepoint.rollback()

    def test_writer_gate_waits_for_active_writer_and_rejects_reconnect(self):
        from scripts.upload_job_security import UPLOAD_JOB_WRITER_LOCK_ID

        writer = self.engine.connect()
        self.addCleanup(writer.close)
        writer_transaction = writer.begin()
        writer.execute(
            sa.text("SELECT vervfy_storage.assert_upload_jobs_available()")
        )

        started = threading.Event()
        acquired = threading.Event()
        release = threading.Event()

        def acquire_gate():
            with self.engine.connect() as connection:
                started.set()
                connection.execute(
                    sa.text("SELECT pg_catalog.pg_advisory_lock(:lock_id)"),
                    {"lock_id": UPLOAD_JOB_WRITER_LOCK_ID},
                )
                connection.commit()
                acquired.set()
                release.wait(timeout=10)
                connection.execute(
                    sa.text("SELECT pg_catalog.pg_advisory_unlock(:lock_id)"),
                    {"lock_id": UPLOAD_JOB_WRITER_LOCK_ID},
                )
                connection.commit()

        gate_thread = threading.Thread(target=acquire_gate, daemon=True)
        gate_thread.start()
        self.assertTrue(started.wait(timeout=5))
        self.assertFalse(acquired.wait(timeout=0.2))
        writer_transaction.commit()
        self.assertTrue(acquired.wait(timeout=5))

        try:
            with self.engine.connect() as connection:
                transaction = connection.begin()
                with self.assertRaises(DBAPIError):
                    connection.execute(
                        sa.text(
                            "SELECT vervfy_storage.assert_upload_jobs_available()"
                        )
                    )
                transaction.rollback()
            with self.engine.connect() as connection:
                transaction = connection.begin()
                with self.assertRaises(DBAPIError):
                    connection.execute(
                        sa.text("""
                            INSERT INTO public.upload_jobs(
                                id,user_id,filename,storage_path,created_at,status
                            ) VALUES (:id,'a','gate.mp3','gate/path',1,'pending')
                        """),
                        {"id": f"gate-{uuid.uuid4()}"},
                    )
                transaction.rollback()
        finally:
            release.set()
            gate_thread.join(timeout=10)
        self.assertFalse(gate_thread.is_alive())

    def test_0053_production_postflight_checks_worker_boundary(self):
        from scripts import production_migration

        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.execute(
                sa.text(
                    "SELECT vervfy_storage.set_upload_jobs_maintenance(true)"
                )
            )
            connection.exec_driver_sql("RESET ROLE")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            production_migration._verify_upload_job_worker_access_postflight(
                connection
            )
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            from scripts import storage_production_migration

            storage_production_migration._check_storage_acl_inventory(
                connection,
                owner="vervfy_storage_lifecycle_owner",
                executor="vervfy_storage_cleanup",
                worker="storage_cleanup_worker",
                writer_gate_active=True,
            )
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.execute(
                sa.text(
                    "SELECT vervfy_storage.set_upload_jobs_maintenance(false)"
                )
            )
            connection.exec_driver_sql("RESET ROLE")


class UploadWorkerPrivilegeProductionPreflightTests(unittest.TestCase):
    migration_target = "0052_upload_job_access"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_0052_exact_source_passes_0053_production_preflight(self):
        from scripts import production_migration

        with self.engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL ROLE migration_owner")
            production_migration._check_upload_job_worker_access_preflight(
                connection
            )


class ListeningDurationMigrationPostgresTests(unittest.TestCase):
    migration_target = "head"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_0055_adds_nullable_measured_duration_with_bounds(self):
        with self.engine.connect() as connection:
            column = connection.execute(
                sa.text(
                    """
                    SELECT is_nullable, data_type
                    FROM information_schema.columns
                    WHERE table_schema='public'
                      AND table_name='track_listens'
                      AND column_name='listened_seconds'
                    """
                )
            ).one()
            constraint = connection.execute(
                sa.text(
                    """
                    SELECT pg_get_constraintdef(oid)
                    FROM pg_constraint
                    WHERE conrelid='public.track_listens'::regclass
                      AND conname='ck_track_listens_listened_seconds'
                    """
                )
            ).scalar_one()

        self.assertEqual(tuple(column), ("YES", "double precision"))
        # PostgreSQL versions differ in pg_get_constraintdef formatting;
        # normalize its explicit numeric casts and grouping before assertions.
        normalized_constraint = re.sub(
            r"\\((\\d+)\\)::double precision", r"\\1", constraint
        ).replace("(", "").replace(")", "")
        self.assertIn("listened_seconds >= 0", normalized_constraint)
        self.assertIn("listened_seconds <= 86400", normalized_constraint)



class UploadMaintenanceGateRlsMigrationTests(unittest.TestCase):
    migration_target = "0055_listening_duration"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)

    def test_0056_forces_rls_and_limits_direct_table_access_to_owner(self):
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.migration_url,
                "MIGRATION_DATABASE_URL": self.migration_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0056_upload_maintenance_gate_rls",
            )

        with self.engine.begin() as connection:
            state = connection.execute(sa.text("""
                SELECT relation.relrowsecurity, relation.relforcerowsecurity,
                       pg_catalog.pg_get_userbyid(relation.relowner),
                       (SELECT role.rolsuper OR role.rolbypassrls
                        FROM pg_catalog.pg_roles AS role
                        WHERE role.rolname='vervfy_storage_lifecycle_owner'),
                       pg_catalog.has_table_privilege(
                           'app_runtime',
                           'vervfy_storage.upload_jobs_maintenance_gate',
                           'SELECT,INSERT,UPDATE,DELETE'
                       ),
                       pg_catalog.has_table_privilege(
                           'storage_cleanup_worker',
                           'vervfy_storage.upload_jobs_maintenance_gate',
                           'SELECT,INSERT,UPDATE,DELETE'
                       ),
                       NOT EXISTS (
                           SELECT 1
                           FROM pg_catalog.aclexplode(
                               COALESCE(
                                   relation.relacl,
                                   pg_catalog.acldefault('r'::"char", relation.relowner)
                               )
                           ) AS acl
                           WHERE acl.grantee <> relation.relowner
                             AND acl.grantee <> 0
                       )
                FROM pg_catalog.pg_class AS relation
                JOIN pg_catalog.pg_namespace AS namespace
                  ON namespace.oid=relation.relnamespace
                WHERE namespace.nspname='vervfy_storage'
                  AND relation.relname='upload_jobs_maintenance_gate'
            """)).one()
            self.assertEqual(tuple(state), (
                True, True, "vervfy_storage_lifecycle_owner",
                False, False, False, True,
            ))
            policy = connection.execute(sa.text("""
                SELECT roles.rolname, policy.qual, policy.with_check
                FROM pg_catalog.pg_policies AS policy
                CROSS JOIN LATERAL unnest(policy.roles) AS policy_role(role_name)
                JOIN pg_catalog.pg_roles AS roles
                  ON roles.rolname=policy_role.role_name
                WHERE policy.schemaname='vervfy_storage'
                  AND policy.tablename='upload_jobs_maintenance_gate'
                  AND policy.policyname='upload_jobs_maintenance_gate_owner'
            """)).one()
            self.assertEqual(policy.rolname, "vervfy_storage_lifecycle_owner")
            self.assertEqual(policy.qual, "true")
            self.assertEqual(policy.with_check, "true")

        # The SECURITY DEFINER maintenance API must remain usable by its owner.
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "SELECT vervfy_storage.set_upload_jobs_maintenance(false)"
            )
            connection.exec_driver_sql(
                "SELECT vervfy_storage.set_upload_jobs_maintenance(true)"
            )
