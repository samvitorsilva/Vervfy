"""Isolated PostgreSQL catalog tests for migration 0046 checks."""

import importlib.util
import os
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic/versions/0046_account_rls_remediation.py"


@contextmanager
def rollback_savepoint(connection):
    savepoint = connection.begin_nested()
    try:
        yield
    finally:
        if savepoint.is_active:
            savepoint.rollback()


@contextmanager
def as_migration_login(connection):
    connection.exec_driver_sql("SET LOCAL ROLE vervfy_prod_migrator")
    try:
        yield
    finally:
        connection.exec_driver_sql("RESET ROLE")


def load_migration():
    spec = importlib.util.spec_from_file_location(
        "account_rls_0046_default_acl_test", MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TableDefaultAclPostgresTests(unittest.TestCase):
    """Run the catalog helper against a temporary cluster without Alembic."""

    @classmethod
    def setUpClass(cls):
        if os.getuid() == 0:
            raise unittest.SkipTest("initdb refuses to run as root")
        initdb = shutil.which("initdb")
        pg_ctl = shutil.which("pg_ctl")
        if not initdb or not pg_ctl:
            raise unittest.SkipTest("Requires local initdb and pg_ctl binaries")

        cls.directory = tempfile.TemporaryDirectory(
            prefix="vervfy-0046-default-acl-"
        )
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name)
        cls.env = {key: value for key, value in os.environ.items()
                   if not key.startswith("PG")}

        subprocess.run(
            [
                initdb,
                "-D", str(cls.root / "data"),
                "-A", "trust",
                "-U", "postgres",
                "--no-locale",
                "--encoding=UTF8",
            ],
            env=cls.env,
            check=True,
            capture_output=True,
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]

        subprocess.run(
            [
                pg_ctl,
                "-D", str(cls.root / "data"),
                "-l", str(cls.root / "postgres.log"),
                "-o",
                (
                    f"-p {cls.port} -k {cls.root} -c listen_addresses='' "
                    "-c unix_socket_permissions=0700"
                ),
                "-w", "start",
            ],
            env=cls.env,
            check=True,
            capture_output=True,
        )
        cls.addClassCleanup(
            subprocess.run,
            [pg_ctl, "-D", str(cls.root / "data"), "-m", "fast", "-w", "stop"],
            env=cls.env,
            check=True,
            capture_output=True,
        )

        cls.admin_url = sa.engine.URL.create(
            "postgresql+psycopg",
            username="postgres",
            database="postgres",
            query={"host": str(cls.root), "port": str(cls.port)},
        )
        cls.admin_engine = sa.create_engine(cls.admin_url)
        cls.addClassCleanup(cls.admin_engine.dispose)
        with cls.admin_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as admin:
            admin.exec_driver_sql("CREATE DATABASE vervfy_0046_acl_test")
            admin.exec_driver_sql(
                "CREATE ROLE supabase_admin LOGIN SUPERUSER CREATEROLE"
            )

        cls.provider_admin_url = cls.admin_url.set(username="supabase_admin")
        cls.provider_admin_engine = sa.create_engine(cls.provider_admin_url)
        cls.addClassCleanup(cls.provider_admin_engine.dispose)
        with cls.provider_admin_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as admin:
            admin.exec_driver_sql(
                "ALTER ROLE postgres RENAME TO bootstrap_admin"
            )
            admin.exec_driver_sql(
                "CREATE ROLE postgres LOGIN CREATEDB CREATEROLE NOSUPERUSER"
            )
            admin.exec_driver_sql("ALTER DATABASE postgres OWNER TO postgres")
            admin.exec_driver_sql(
                "ALTER DATABASE vervfy_0046_acl_test OWNER TO postgres"
            )

        cls.test_engine = sa.create_engine(
            cls.provider_admin_url.set(database="vervfy_0046_acl_test")
        )
        cls.addClassCleanup(cls.test_engine.dispose)
        with cls.test_engine.begin() as connection:
            for schema in ("storage", "graphql", "graphql_public"):
                connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
            connection.exec_driver_sql(
                "CREATE ROLE vervfy_prod_migrator LOGIN NOINHERIT NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE app_runtime NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE vervfy_rls_data_owner NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE vervfy_identity_lookup_owner NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE vervfy_storage_lifecycle_owner NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE anon NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE authenticated NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE service_role NOLOGIN NOSUPERUSER"
            )
            connection.exec_driver_sql(
                "CREATE ROLE supabase_etl_admin LOGIN NOSUPERUSER "
                "BYPASSRLS REPLICATION"
            )
            connection.exec_driver_sql(
                "CREATE ROLE supabase_read_only_user LOGIN NOSUPERUSER "
                "BYPASSRLS NOREPLICATION"
            )
            connection.exec_driver_sql(
                "GRANT pg_read_all_data TO supabase_etl_admin "
                "WITH ADMIN FALSE, INHERIT TRUE, SET TRUE"
            )
            connection.exec_driver_sql(
                "GRANT pg_read_all_data TO supabase_read_only_user "
                "WITH ADMIN FALSE, INHERIT TRUE, SET TRUE"
            )
            connection.execute(sa.text("""
                UPDATE pg_catalog.pg_auth_members
                SET grantor='supabase_admin'::regrole
                WHERE roleid='pg_read_all_data'::regrole
                  AND member IN (
                      'supabase_etl_admin'::regrole,
                      'supabase_read_only_user'::regrole
                  )
            """))
            connection.exec_driver_sql("""
                GRANT USAGE,CREATE ON SCHEMA public,storage,graphql,graphql_public
                TO vervfy_prod_migrator
            """)
            connection.exec_driver_sql("""
                GRANT CREATE ON DATABASE vervfy_0046_acl_test
                TO vervfy_prod_migrator
            """)
            connection.exec_driver_sql("""
                GRANT vervfy_prod_migrator TO postgres
                    WITH ADMIN FALSE, INHERIT TRUE, SET TRUE
            """)
            connection.exec_driver_sql("""
                GRANT vervfy_identity_lookup_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql("""
                GRANT vervfy_rls_data_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql("""
                GRANT vervfy_storage_lifecycle_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.execute(sa.text("""
                UPDATE pg_catalog.pg_auth_members
                SET grantor='postgres'::regrole
                WHERE (roleid='vervfy_prod_migrator'::regrole
                       AND member='postgres'::regrole)
                   OR (roleid IN (
                       'vervfy_identity_lookup_owner'::regrole,
                       'vervfy_rls_data_owner'::regrole,
                       'vervfy_storage_lifecycle_owner'::regrole
                   )
                       AND member='vervfy_prod_migrator'::regrole)
            """))
        cls.migration = load_migration()

    def setUp(self):
        self.connection = self.test_engine.connect()
        self.addCleanup(self.connection.close)
        self.transaction = self.connection.begin()
        self.addCleanup(self.transaction.rollback)

    def _grant_default_select(
        self, scope_sql, grantee, owner="vervfy_prod_migrator", grant_option=False
    ):
        option = " WITH GRANT OPTION" if grant_option else ""
        self.connection.exec_driver_sql(f"SET LOCAL ROLE {owner}")
        try:
            self.connection.exec_driver_sql(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} "
                f"{scope_sql} GRANT SELECT ON TABLES TO {grantee}{option}"
            )
        finally:
            self.connection.exec_driver_sql("RESET ROLE")

    def _assert_rejected(self, *, scope_name, owner, grantee, grant_option):
        schema_name = "<global>" if scope_name == "global" else scope_name
        diagnostic = (
            rf"owner={re.escape(owner)}, schema={re.escape(schema_name)}, "
            rf"grantee={re.escape(grantee)}, grantor=[^,]+, "
            rf"privilege=SELECT, grant_option={grant_option}"
        )
        with self.assertRaisesRegex(RuntimeError, diagnostic):
            with as_migration_login(self.connection):
                self.migration._check_exposed_role_table_defaults(self.connection)

    def test_global_and_schema_specific_exposed_role_defaults_are_rejected(self):
        scopes = (
            ("global", ""),
            ("public", "IN SCHEMA public"),
            ("storage", "IN SCHEMA storage"),
            ("graphql", "IN SCHEMA graphql"),
            ("graphql_public", "IN SCHEMA graphql_public"),
        )
        owners = ("vervfy_prod_migrator",)
        for scope_name, scope_sql in scopes:
            for owner in owners:
                for grantee, grant_option in (
                    ("PUBLIC", False),
                    ("anon", False),
                    ("authenticated", True),
                    ("service_role", True),
                ):
                    with (
                        self.subTest(
                            scope=scope_name, owner=owner, grantee=grantee
                        ),
                        rollback_savepoint(self.connection),
                    ):
                        self._grant_default_select(
                            scope_sql, grantee, owner, grant_option
                        )
                        self._assert_rejected(
                            scope_name=scope_name,
                            owner=owner,
                            grantee=grantee,
                            grant_option=grant_option,
                        )

    def test_inherited_and_set_role_default_grantees_are_rejected(self):
        scopes = (
            ("global", ""),
            ("public", "IN SCHEMA public"),
            ("storage", "IN SCHEMA storage"),
            ("graphql", "IN SCHEMA graphql"),
            ("graphql_public", "IN SCHEMA graphql_public"),
        )
        owners = ("vervfy_prod_migrator",)
        for scope_name, scope_sql in scopes:
            for owner in owners:
                for exposed_role in ("anon", "authenticated", "service_role"):
                    for name, inherit, can_set, expected in (
                        (f"{exposed_role}_inherited_reader", True, False, (True, False)),
                        (f"{exposed_role}_set_reader", False, True, (False, True)),
                    ):
                        with (
                            self.subTest(
                                scope=scope_name,
                                owner=owner,
                                exposed_role=exposed_role,
                                role=name,
                            ),
                            rollback_savepoint(self.connection),
                        ):
                            self.connection.exec_driver_sql(f"CREATE ROLE {name} NOLOGIN")
                            self.connection.exec_driver_sql(
                                f"GRANT {name} TO {exposed_role} WITH "
                                f"INHERIT {str(inherit).upper()}, "
                                f"SET {str(can_set).upper()}, ADMIN FALSE"
                            )
                            access = self.connection.execute(
                                sa.text("""
                                    SELECT pg_catalog.pg_has_role(
                                               CAST(:exposed_role AS regrole),
                                               CAST(:role AS regrole),'USAGE'
                                           ),
                                           pg_catalog.pg_has_role(
                                               CAST(:exposed_role AS regrole),
                                               CAST(:role AS regrole),'SET'
                                           )
                                """),
                                {"exposed_role": exposed_role, "role": name},
                            ).one()
                            self.assertEqual(tuple(access), expected)

                            self._grant_default_select(
                                scope_sql, name, owner=owner
                            )
                            self._assert_rejected(
                                scope_name=scope_name,
                                owner=owner,
                                grantee=name,
                                grant_option=False,
                            )

    def test_unwatched_owners_and_schemas_are_accepted(self):
        cases = (
            ("global", "", "unrelated_default_acl_owner"),
            ("public", "IN SCHEMA public", "unrelated_default_acl_owner"),
            ("unrelated_schema", "IN SCHEMA unrelated_schema", "postgres"),
            ("unrelated_schema", "IN SCHEMA unrelated_schema", "supabase_admin"),
            (
                "unrelated_schema",
                "IN SCHEMA unrelated_schema",
                "vervfy_prod_migrator",
            ),
            (
                "unrelated_schema",
                "IN SCHEMA unrelated_schema",
                "vervfy_rls_data_owner",
            ),
        )
        self.connection.exec_driver_sql("CREATE SCHEMA unrelated_schema")
        self.connection.exec_driver_sql(
            "CREATE ROLE unrelated_default_acl_owner NOLOGIN"
        )
        for scope_name, scope_sql, owner in cases:
            with (
                self.subTest(scope=scope_name, owner=owner),
                rollback_savepoint(self.connection),
            ):
                self.connection.exec_driver_sql(
                    "CREATE ROLE unrelated_default_acl_reader NOLOGIN"
                )
                self._grant_default_select(
                    scope_sql,
                    "anon",
                    owner=owner,
                )
                with as_migration_login(self.connection):
                    self.migration._check_exposed_role_table_defaults(
                        self.connection
                    )

    def test_provider_defaults_do_not_apply_to_migration_created_tables(self):
        scopes = (
            ("global", "", "public"),
            ("public", "IN SCHEMA public", "public"),
            ("storage", "IN SCHEMA storage", "storage"),
            ("graphql", "IN SCHEMA graphql", "graphql"),
            ("graphql_public", "IN SCHEMA graphql_public", "graphql_public"),
        )
        for scope_name, scope_sql, schema in scopes:
            for owner in ("postgres", "supabase_admin"):
                with (
                    self.subTest(scope=scope_name, owner=owner),
                    rollback_savepoint(self.connection),
                ):
                    self._grant_default_select(scope_sql, "PUBLIC", owner=owner)
                    self._grant_default_select(scope_sql, "anon", owner=owner)
                    with as_migration_login(self.connection):
                        self.migration._check_exposed_role_table_defaults(
                            self.connection
                        )
                        table = f"{schema}.provider_default_probe"
                        self.connection.exec_driver_sql(
                            f"CREATE TABLE {table} (id integer)"
                        )
                        for exposed_role in (
                            "anon",
                            "authenticated",
                            "service_role",
                        ):
                            self.assertFalse(
                                self.connection.execute(
                                    sa.text(
                                        "SELECT pg_catalog.has_table_privilege("
                                        ":role,:table,'SELECT')"
                                    ),
                                    {"role": exposed_role, "table": table},
                                ).scalar_one()
                            )

    def test_owner_function_defaults_remain_fail_closed(self):
        self.connection.exec_driver_sql("SET LOCAL ROLE vervfy_rls_data_owner")
        try:
            self.connection.exec_driver_sql(
                "ALTER DEFAULT PRIVILEGES FOR ROLE vervfy_rls_data_owner "
                "GRANT EXECUTE ON FUNCTIONS TO anon"
            )
        finally:
            self.connection.exec_driver_sql("RESET ROLE")
        with self.assertRaisesRegex(RuntimeError, "Unexpected function default"):
            self.migration._check_owner_function_defaults(self.connection)

    def test_exact_postgres_to_migrator_set_role_edge_is_allowed(self):
        with as_migration_login(self.connection):
            self.migration._check_migration_role_memberships(self.connection)
            self.connection.exec_driver_sql("CREATE SCHEMA vervfy_rls")
            self.connection.exec_driver_sql(
                "GRANT USAGE ON SCHEMA vervfy_rls TO vervfy_prod_migrator"
            )
            self.migration._check_private_schema_role_access(self.connection)

    def test_supabase_admin_is_an_explicitly_validated_superuser(self):
        state = self.connection.execute(sa.text("""
            SELECT rolcanlogin,rolsuper
            FROM pg_catalog.pg_roles
            WHERE rolname='supabase_admin'
        """)).one()
        self.assertEqual(tuple(state), (True, True))
        self.migration._check_supabase_admin_role(self.connection)

    def test_unexpected_superusers_are_rejected(self):
        with patch.object(
            self.migration,
            "APPROVED_SUPERUSERS",
            ("supabase_admin", "bootstrap_admin"),
        ):
            self.migration._check_superuser_catalog(self.connection)
            self.connection.exec_driver_sql(
                "CREATE ROLE unexpected_superuser LOGIN SUPERUSER"
            )
            with self.assertRaisesRegex(
                RuntimeError, "Unexpected superuser roles: unexpected_superuser"
            ):
                self.migration._check_superuser_catalog(self.connection)

    def test_application_roles_cannot_reach_migration_privileges(self):
        for role in ("app_runtime", "anon", "authenticated", "service_role"):
            with self.subTest(role=role), rollback_savepoint(self.connection):
                self.connection.exec_driver_sql(
                    f"GRANT vervfy_prod_migrator TO {role} "
                    "WITH ADMIN FALSE, INHERIT TRUE, SET TRUE"
                )
                with as_migration_login(self.connection):
                    with self.assertRaisesRegex(
                        RuntimeError, "Unexpected membership graph"
                    ):
                        self.migration._check_migration_role_memberships(
                            self.connection
                        )

    def test_builtin_data_roles_with_exact_provider_memberships_are_scoped(self):
        self.connection.exec_driver_sql("CREATE SCHEMA vervfy_rls")
        builtin_access = self.connection.execute(sa.text("""
            SELECT roles.rolname,
                   pg_catalog.has_schema_privilege(
                       roles.oid,'vervfy_rls','USAGE'
                   ) AS has_usage,
                   EXISTS(
                       SELECT 1
                       FROM pg_catalog.pg_namespace AS schema
                       CROSS JOIN LATERAL pg_catalog.aclexplode(
                           COALESCE(
                               schema.nspacl,
                               pg_catalog.acldefault('n'::"char",schema.nspowner)
                           )
                       ) AS acl
                       WHERE schema.nspname='vervfy_rls'
                         AND acl.grantee=roles.oid
                   ) AS has_direct_acl,
                   EXISTS(
                       SELECT 1 FROM pg_catalog.pg_auth_members AS membership
                       WHERE membership.roleid=roles.oid
                          OR membership.member=roles.oid
                   ) AS has_membership
            FROM pg_catalog.pg_roles AS roles
            WHERE roles.rolname IN ('pg_read_all_data','pg_write_all_data')
            ORDER BY roles.rolname
        """)).all()
        self.assertEqual(
            {row.rolname for row in builtin_access},
            {"pg_read_all_data", "pg_write_all_data"},
        )
        self.assertTrue(all(row.has_usage for row in builtin_access))
        self.assertFalse(any(row.has_direct_acl for row in builtin_access))
        provider_memberships = self.connection.execute(sa.text("""
            SELECT member.rolname,grantor.rolname,
                   membership.admin_option,
                   membership.inherit_option,
                   membership.set_option
            FROM pg_catalog.pg_auth_members AS membership
            JOIN pg_catalog.pg_roles AS granted
              ON granted.oid=membership.roleid
            JOIN pg_catalog.pg_roles AS member
              ON member.oid=membership.member
            JOIN pg_catalog.pg_roles AS grantor
              ON grantor.oid=membership.grantor
            WHERE granted.rolname='pg_read_all_data'
              AND member.rolname IN (
                  'supabase_etl_admin','supabase_read_only_user'
              )
            ORDER BY member.rolname
        """)).all()
        self.assertEqual(
            [tuple(row) for row in provider_memberships],
            [
                ("supabase_etl_admin", "supabase_admin", False, True, True),
                ("supabase_read_only_user", "supabase_admin", False, True, True),
            ],
        )

        member_paths = self.connection.execute(sa.text("""
            SELECT pg_catalog.pg_has_role(
                       'service_role','pg_read_all_data','USAGE'
                   ),
                   pg_catalog.pg_has_role(
                       'service_role','pg_read_all_data','SET'
                   )
        """)).one()
        self.assertEqual(tuple(member_paths), (False, False))
        self.migration._check_private_schema_role_access(self.connection)

    def test_exact_production_provider_read_all_memberships_are_allowed(self):
        with as_migration_login(self.connection):
            membership = self.connection.execute(sa.text("""
                SELECT member.rolname,grantor.rolname,
                       m.admin_option,m.inherit_option,m.set_option
                FROM pg_catalog.pg_auth_members AS m
                JOIN pg_catalog.pg_roles AS member ON member.oid=m.member
                JOIN pg_catalog.pg_roles AS granted ON granted.oid=m.roleid
                JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=m.grantor
                WHERE granted.rolname='pg_read_all_data'
                  AND member.rolname IN (
                      'supabase_etl_admin','supabase_read_only_user'
                  )
                ORDER BY member.rolname
            """)).all()
            self.assertEqual(
                [tuple(row) for row in membership],
                [
                    ("supabase_etl_admin", "supabase_admin", False, True, True),
                    ("supabase_read_only_user", "supabase_admin", False, True, True),
                ],
            )
            self.connection.exec_driver_sql("CREATE SCHEMA vervfy_rls")
            self.connection.exec_driver_sql(
                "GRANT USAGE ON SCHEMA vervfy_rls "
                "TO app_runtime, vervfy_rls_data_owner"
            )
            effective_paths = self.connection.execute(sa.text("""
                SELECT pg_catalog.pg_has_role(
                           'supabase_etl_admin','pg_read_all_data','USAGE'
                       ),
                       pg_catalog.pg_has_role(
                           'supabase_read_only_user','pg_read_all_data','SET'
                       ),
                       pg_catalog.pg_has_role(
                           'anon','pg_read_all_data','USAGE'
                       ),
                       pg_catalog.pg_has_role(
                           'app_runtime','pg_read_all_data','SET'
                       )
            """)).one()
            self.assertEqual(tuple(effective_paths), (True, True, False, False))
            self.migration._check_private_schema_role_access(
                self.connection
            )

    def test_application_role_cannot_inherit_provider_read_all_role(self):
        for role in ("app_runtime", "anon", "authenticated", "service_role"):
            with (
                self.subTest(role=role),
                rollback_savepoint(self.connection),
            ):
                self.connection.exec_driver_sql(
                    f"GRANT pg_read_all_data TO {role} "
                    "WITH ADMIN FALSE, INHERIT TRUE, SET FALSE"
                )
                with as_migration_login(self.connection):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "Application-facing roles",
                    ):
                        self.migration._check_approved_provider_read_all_memberships(
                            self.connection
                        )

    def test_provider_membership_options_must_match_exact_configuration(self):
        self.connection.exec_driver_sql(
            "GRANT pg_read_all_data TO supabase_etl_admin "
            "WITH ADMIN FALSE, INHERIT FALSE, SET FALSE"
        )
        with as_migration_login(self.connection):
            with self.assertRaisesRegex(
                RuntimeError,
                "approved configuration",
            ):
                self.migration._check_approved_provider_read_all_memberships(
                    self.connection
                )

    def test_arbitrary_role_cannot_assume_provider_read_all_role(self):
        self.connection.exec_driver_sql(
            "CREATE ROLE arbitrary_reader LOGIN"
        )
        self.connection.exec_driver_sql(
            "GRANT pg_read_all_data TO arbitrary_reader "
            "WITH ADMIN FALSE, INHERIT TRUE, SET TRUE"
        )
        self.connection.exec_driver_sql("CREATE SCHEMA vervfy_rls")
        self.connection.exec_driver_sql(
            "GRANT USAGE ON SCHEMA vervfy_rls "
            "TO app_runtime, vervfy_rls_data_owner"
        )
        with as_migration_login(self.connection):
            with self.assertRaisesRegex(RuntimeError, "arbitrary_reader"):
                self.migration._check_private_schema_role_access(
                    self.connection
                )

    def test_inherited_builtin_data_role_access_is_rejected(self):
        self.connection.exec_driver_sql("CREATE SCHEMA vervfy_rls")
        self.connection.exec_driver_sql("CREATE ROLE inherited_reader LOGIN")
        self.connection.exec_driver_sql(
            "GRANT pg_read_all_data TO inherited_reader "
            "WITH INHERIT TRUE, SET FALSE"
        )
        self.assertTrue(self.connection.execute(sa.text("""
            SELECT pg_catalog.has_schema_privilege(
                'inherited_reader','vervfy_rls','USAGE'
            )
        """)).scalar_one())
        with self.assertRaisesRegex(RuntimeError, "inherited_reader"):
            self.migration._check_private_schema_role_access(self.connection)

    def test_set_role_builtin_data_role_access_is_rejected(self):
        self.connection.exec_driver_sql("CREATE SCHEMA vervfy_rls")
        self.connection.exec_driver_sql("CREATE ROLE set_reader LOGIN")
        self.connection.exec_driver_sql(
            "GRANT pg_write_all_data TO set_reader "
            "WITH INHERIT FALSE, SET TRUE"
        )
        self.assertFalse(self.connection.execute(sa.text("""
            SELECT pg_catalog.has_schema_privilege(
                'set_reader','vervfy_rls','USAGE'
            )
        """)).scalar_one())
        self.assertTrue(self.connection.execute(sa.text("""
            SELECT pg_catalog.pg_has_role(
                'set_reader','pg_write_all_data','SET'
            )
        """)).scalar_one())
        with self.assertRaisesRegex(RuntimeError, "set_reader"):
            self.migration._check_private_schema_role_access(self.connection)


if __name__ == "__main__":
    unittest.main()
