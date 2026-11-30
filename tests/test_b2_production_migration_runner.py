"""Guard and disposable PostgreSQL tests for the forward-only B2 migration."""

from __future__ import annotations

import os
import sys
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_staging_migrations as fixtures
from scripts import storage_production_b2_migration as runner
from scripts import storage_production_migration as core
from storage_internal_acl import PRESERVED_GRANT_ROLES, TARGETS, _full_table_privileges
from storage_namespace import NamespaceBinding, initialize_namespace


class B2MigrationGuards(unittest.TestCase):
    def test_migration_chain_is_exact_and_forward_only(self):
        runner.validate_b2_migration_chain()
        self.assertEqual(runner.B2_START_REVISION, "0037_b2_track_runtime_api")
        self.assertEqual(runner.B2_TARGET_REVISION, "0038_b2_direct_upload")
        self.assertEqual(
            runner.B2_AUTHORIZATION,
            "0037_b2_track_runtime_api..0038_b2_direct_upload",
        )

    def test_target_requires_exact_start_boundary_and_disabled_b2(self):
        for env in (
            {"VERVFY_PRODUCTION_START_REVISION": "0034_storage_byte_reservations"},
            {"VERVFY_PRODUCTION_START_REVISION": "0036_b2_disabled"},
            {
                "VERVFY_PRODUCTION_START_REVISION": runner.B2_START_REVISION,
                "VERVFY_B2_ENABLED": "1",
            },
            {
                "VERVFY_PRODUCTION_START_REVISION": runner.B2_START_REVISION,
                "VERVFY_B2_ACCOUNT_ALLOWLIST": "synthetic-account",
            },
        ):
            with self.subTest(env=env), self.assertRaises(runner.B2MigrationBlocked):
                runner.load_b2_target(env)

    def test_upgrade_requires_explicit_paused_writer_confirmation(self):
        target = object()
        with self.assertRaisesRegex(runner.B2MigrationBlocked, "confirmation"):
            runner.run_upgrade(target, "2099-01-01T00:00:00Z", writers_paused=False)


class B2ProductionMigrationPostgresTests(unittest.TestCase):
    """Upgrade one synthetic database through the guarded 0037→0038 path."""

    migration_target = "0037_b2_track_runtime_api"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.migration_owner = sa.create_engine(cls.url.set(username="migration_owner"))
        cls.addClassCleanup(cls.migration_owner.dispose)
        # Production provisioning grants postgres on the cache tables. The
        # migrations preserve those grants, so seed the same reviewed ACL in
        # this disposable B2 runner fixture.
        with cls.engine.begin() as connection:
            # These Data API roles exist in Supabase, but not in initdb.
            for role in ("anon", "authenticated", "service_role"):
                bypass = "BYPASSRLS" if role == "service_role" else "NOBYPASSRLS"
                connection.exec_driver_sql(
                    f"CREATE ROLE {role} NOLOGIN INHERIT NOSUPERUSER "
                    f"{bypass} NOCREATEDB NOCREATEROLE NOREPLICATION"
                )
                connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            attributes = connection.exec_driver_sql("""
                SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolbypassrls,
                       rolcreatedb,rolcreaterole,rolreplication
                FROM pg_catalog.pg_roles
                WHERE rolname IN ('anon','authenticated','service_role','app_runtime')
                ORDER BY rolname
            """).all()
            expected = [
                (role, role == "app_runtime", True, False,
                 role == "service_role", False, False, False)
                for role in ("anon", "app_runtime", "authenticated", "service_role")
            ]
            if [tuple(row) for row in attributes] != expected:
                raise AssertionError(f"Fixture role attributes: expected={expected!r}, actual={attributes!r}")
            for role in ("anon", "authenticated", "service_role"):
                if connection.exec_driver_sql(
                    f"SELECT count(*) FROM pg_catalog.pg_auth_members "
                    f"WHERE member='{role}'::regrole"
                ).scalar_one():
                    raise AssertionError(f"Unexpected fixture membership for {role}")
            connection.exec_driver_sql(
                "GRANT ALL PRIVILEGES ON TABLE public.artist_images, "
                "public.track_cover_cache TO postgres"
            )
        cls._verify_internal_acl_catalog()
        with cls.migration_owner.begin() as connection:
            from storage_internal_acl import check_internal_acls

            check_internal_acls(connection)
        with cls.engine.begin() as connection:
            initialize_namespace(
                connection,
                NamespaceBinding(
                    uuid.UUID("31daf7cc-8563-411f-94c7-944d607d1ef1"),
                    "production",
                    "https://llxmskxxchpmeavorusj.supabase.co",
                    "songs",
                ),
            )
        with cls.migration_owner.begin() as connection:
            connection.exec_driver_sql("SET ROLE vervfy_storage_lifecycle_owner")
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reservation_token,upload_verified,reserved_bytes
                ) VALUES (
                    '84de98b9-c4a7-4dbe-a767-edc2d5f04917',1,NULL,
                    'legacy/synthetic-preservation.wav','legacy','legacy','hold',
                    NULL,false,4096
                )
            """))
            connection.exec_driver_sql("RESET ROLE")

        with cls.engine.connect() as connection:
            cls.before_accounts = cls.account_snapshot(connection)
        cls.target = core.ProductionTarget(
            cls.url.set(username="migration_owner"),
            core.PRODUCTION_PROJECT_REF,
            "postgres",
            "migration_owner",
            "direct",
            runner.B2_START_REVISION,
        )

    @classmethod
    def _verify_internal_acl_catalog(cls):
        """Verify owners and retained postgres grants directly from catalogs."""
        from storage_internal_acl import _full_table_privileges

        with cls.migration_owner.connect() as connection:
            full = _full_table_privileges(connection)
        expected_postgres = {
            "artist_images": {(privilege, False) for privilege in full},
            "track_cover_cache": {(privilege, False) for privilege in full},
            "auth_sessions": set(),
            "alembic_version": set(),
        }
        with cls.migration_owner.begin() as connection:
            owners = dict(connection.exec_driver_sql("""
                SELECT c.relname, pg_catalog.pg_get_userbyid(c.relowner)
                FROM pg_catalog.pg_class c
                WHERE c.oid IN (
                    'public.alembic_version'::regclass,
                    'public.artist_images'::regclass,
                    'public.auth_sessions'::regclass,
                    'public.track_cover_cache'::regclass
                )
                ORDER BY c.relname
            """).all())
            grants = connection.exec_driver_sql("""
                SELECT c.relname, a.privilege_type, a.is_grantable
                FROM pg_catalog.pg_class c
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(c.relacl, pg_catalog.acldefault('r'::"char", c.relowner))
                ) a
                WHERE c.oid IN (
                    'public.alembic_version'::regclass,
                    'public.artist_images'::regclass,
                    'public.auth_sessions'::regclass,
                    'public.track_cover_cache'::regclass
                )
                  AND a.grantee = 'postgres'::regrole
                ORDER BY c.relname, a.privilege_type
            """).all()
        actual_postgres = {table: set() for table in expected_postgres}
        for table, privilege, grantable in grants:
            actual_postgres[table].add((privilege, bool(grantable)))
        expected_owners = {table: "migration_owner" for table in expected_postgres}
        if owners != expected_owners or actual_postgres != expected_postgres:
            expected_grants = {
                table: sorted(grants)
                for table, grants in expected_postgres.items()
            }
            actual_grants = {
                table: sorted(grants) for table, grants in actual_postgres.items()
            }
            raise AssertionError(
                "Internal ACL catalog mismatch after B2 fixture initialization: "
                f"expected owners={expected_owners!r}, actual owners={owners!r}; "
                f"expected postgres grants={expected_grants!r}, "
                f"actual postgres grants={actual_grants!r}"
            )

    def test_guarded_upgrade_preserves_state_and_keeps_b2_disabled(self):
        from storage_internal_acl import snapshot_acl

        with self.migration_owner.begin() as connection:
            before_acl = snapshot_acl(connection, allow_reviewed_overgrants=False)
        before_accounts = self.account_snapshot(self.engine.connect())
        self.assertEqual(before_accounts, self.before_accounts)
        expiry = (datetime.now(UTC) + timedelta(minutes=10)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        with patch.object(core, "_verify_client_tls"), patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "MIGRATION_DATABASE_URL": "",
                "VERVFY_B2_ENABLED": "0",
                "VERVFY_B2_ACCOUNT_ALLOWLIST": "",
            },
        ):
            try:
                runner.run_check(self.target)
            except core.MigrationBlocked:
                differences = self._internal_acl_differences()
                if differences:
                    self.fail(
                        "Redacted internal ACL expected/actual differences: "
                        f"{differences!r}"
                    )
                raise
            original_postflight = runner._verify_b2_postflight

            def reject_after_postflight(connection, before):
                original_postflight(connection, before)
                raise runner.B2MigrationBlocked("synthetic postflight failure")

            with patch.object(
                runner,
                "_verify_b2_postflight",
                side_effect=reject_after_postflight,
            ), self.assertRaisesRegex(runner.B2MigrationBlocked, "synthetic postflight failure"):
                runner.run_upgrade(self.target, expiry, writers_paused=True)
            with self.engine.connect() as connection:
                self.assertEqual(
                    connection.exec_driver_sql(
                        "SELECT version_num FROM public.alembic_version"
                    ).scalar_one(),
                    runner.B2_START_REVISION,
                )
                self.assertIsNotNone(
                    connection.exec_driver_sql(
                        "SELECT to_regnamespace('vervfy_b2')"
                    ).scalar_one()
                )
                self.assertIsNone(
                    connection.exec_driver_sql(
                        "SELECT to_regprocedure('vervfy_b2.link_ready_track(text,uuid)')"
                    ).scalar_one()
                )
            with self.migration_owner.begin() as connection:
                self.assertEqual(
                    snapshot_acl(connection, allow_reviewed_overgrants=False),
                    before_acl,
                    "Rollback changed internal table owners, RLS, or ACLs",
                )
                connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
                self.assertEqual(
                    tuple(connection.exec_driver_sql(
                        "SELECT tenant_limit_bytes,total_limit_bytes "
                        "FROM vervfy_storage.quota_policy WHERE id=1"
                    ).one()),
                    (157286400, 10737418240),
                )
                connection.exec_driver_sql("RESET ROLE")
            runner.run_upgrade(self.target, expiry, writers_paused=True)

        with self.migration_owner.begin() as connection:
            after_acl = snapshot_acl(connection, allow_reviewed_overgrants=False)
            self.assertEqual(
                after_acl["tables"], before_acl["tables"],
                "0038 changed internal table owners, RLS, or ACLs",
            )

        with self.engine.connect() as connection:
            self.assertEqual(
                connection.exec_driver_sql(
                    "SELECT version_num FROM public.alembic_version"
                ).scalar_one(),
                runner.B2_TARGET_REVISION,
            )
            self.assertEqual(
                self.account_snapshot(connection), self.before_accounts
            )
            self.assertFalse(
                connection.exec_driver_sql(
                    "SELECT enabled FROM vervfy_b2.policy WHERE id=1"
                ).scalar_one()
            )
            self.assertEqual(
                connection.exec_driver_sql("""
                    SELECT tenant_limit_bytes,total_limit_bytes
                    FROM vervfy_storage.quota_policy WHERE id=1
                """).one(),
                (157286400, 10737418240),
            )

    def _internal_acl_differences(self):
        """Return only table/role/privilege details for an ACL failure."""
        with self.migration_owner.connect() as connection:
            full = _full_table_privileges(connection)
        expected = {
            table: sorted(
                [("app_runtime", privilege, False) for privilege in privileges]
                + [
                    (role, privilege, False)
                    for role in PRESERVED_GRANT_ROLES.get(table, ())
                    for privilege in full
                ]
            )
            for table, privileges in TARGETS.items()
        }
        with self.migration_owner.begin() as connection:
            rows = connection.exec_driver_sql("""
                SELECT c.relname, COALESCE(r.rolname, 'PUBLIC'),
                       a.privilege_type, a.is_grantable
                FROM pg_catalog.pg_class c
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(c.relacl, pg_catalog.acldefault('r'::"char", c.relowner))
                ) a
                LEFT JOIN pg_catalog.pg_roles r ON r.oid = a.grantee
                WHERE c.oid IN (
                    'public.alembic_version'::regclass,
                    'public.artist_images'::regclass,
                    'public.auth_sessions'::regclass,
                    'public.track_cover_cache'::regclass
                )
                  AND a.grantee <> c.relowner
                ORDER BY c.relname, 2, 3
            """).all()
        actual = {table: [] for table in TARGETS}
        for table, role, privilege, grantable in rows:
            actual[table].append((role, privilege, bool(grantable)))
        actual = {table: sorted(grants) for table, grants in actual.items()}
        return {
            table: {"expected": expected[table], "actual": actual[table]}
            for table in TARGETS
            if expected[table] != actual[table]
        }
