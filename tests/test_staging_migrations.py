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
import unittest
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
HEAD = "0048_track_cover_cache_reader"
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
        self.assertEqual(script.get_heads(), [HEAD])
        chain = list(script.walk_revisions())
        self.assertEqual(len(chain), 48)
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
        exec(compile(module, str(env_path), "exec"), namespace)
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
            target = getattr(cls, "migration_target", "head")
            if target == "head":
                # Exercise a real 0040 -> 0041 upgrade with pre-existing rows,
                # then install all additive follow-up migrations.
                command.upgrade(config, "0040_atomic_artwork_tombstones")
                command.upgrade(config, "0041_user_storage_quota")
                command.upgrade(config, "head")
            else:
                command.upgrade(config, target)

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
                    and table not in grants.CACHE_TABLES,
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
