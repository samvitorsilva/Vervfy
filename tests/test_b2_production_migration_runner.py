"""Guard and disposable PostgreSQL tests for the forward-only B2 migration."""

from __future__ import annotations

import concurrent.futures
import os
import sys
import threading
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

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
        self.assertEqual(runner.B2_START_REVISION, "0039_b2_artwork_mappings")
        self.assertEqual(runner.B2_TARGET_REVISION, "0040_atomic_artwork_tombstones")
        self.assertEqual(
            runner.B2_AUTHORIZATION,
            "0039_b2_artwork_mappings..0040_atomic_artwork_tombstones",
        )

    def test_target_requires_exact_start_boundary_and_disabled_b2(self):
        for env in (
            {"VERVFY_PRODUCTION_START_REVISION": "0034_storage_byte_reservations"},
            {"VERVFY_PRODUCTION_START_REVISION": "0036_b2_disabled"},
            {"VERVFY_PRODUCTION_START_REVISION": "0037_b2_track_runtime_api"},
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
    """Upgrade one synthetic database through the guarded 0038→0039 path."""

    migration_target = "0039_b2_artwork_mappings"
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
                exists = connection.execute(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=:role)"
                    ),
                    {"role": role},
                ).scalar_one()
                if not exists:
                    connection.exec_driver_sql(
                        f"CREATE ROLE {role} NOLOGIN INHERIT NOSUPERUSER "
                        f"{bypass} NOCREATEDB NOCREATEROLE NOREPLICATION"
                    )
                else:
                    # Another disposable migration fixture may have seeded the
                    # shared role with different attributes; normalize only this
                    # isolated PostgreSQL cluster before asserting the catalog.
                    connection.exec_driver_sql(
                        f"ALTER ROLE {role} NOLOGIN INHERIT NOSUPERUSER "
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
                # This rollback target is 0038, which already owns the
                # track-linking function. Only 0039 artwork objects roll back.
                self.assertIsNotNone(
                    connection.exec_driver_sql(
                        "SELECT to_regprocedure('vervfy_b2.link_ready_track(text,uuid)')"
                    ).scalar_one()
                )
                self.assertIsNotNone(
                    connection.exec_driver_sql(
                        "SELECT to_regclass('vervfy_b2.artwork_objects')"
                    ).scalar_one()
                )
                self.assertIsNone(
                    connection.exec_driver_sql(
                        "SELECT to_regprocedure('vervfy_b2.reset_track_artwork_if_version(text,uuid)')"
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
                "0039 changed internal table owners, RLS, or ACLs",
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
        self._verify_artwork_database_behavior()

    def _verify_artwork_database_behavior(self):
        """Exercise 0039 procedures and security against disposable PostgreSQL."""
        with self.engine.begin() as connection:
            state = connection.exec_driver_sql("""
                SELECT relrowsecurity,relforcerowsecurity,
                       pg_catalog.pg_get_userbyid(relowner)
                FROM pg_catalog.pg_class
                WHERE oid='vervfy_b2.artwork_objects'::regclass
            """).one()
            self.assertEqual(tuple(state), (True, True, "migration_owner"))
            self.assertFalse(
                connection.exec_driver_sql(
                    "SELECT has_table_privilege('app_runtime',"
                    "'vervfy_b2.artwork_objects','SELECT')"
                ).scalar_one()
            )
            lifecycle_artwork_acl = connection.exec_driver_sql("""
                SELECT
                    has_table_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','SELECT'),
                    has_table_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','INSERT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','owner','SELECT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','owner','INSERT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','track_id','SELECT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','track_id','INSERT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','object_id','SELECT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','object_id','INSERT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','linked_at','SELECT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','linked_at','INSERT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','revision','SELECT'),
                    has_column_privilege('vervfy_storage_lifecycle_owner',
                        'vervfy_b2.artwork_objects','revision','INSERT')
            """).one()
            self.assertEqual(
                tuple(lifecycle_artwork_acl),
                (False, False, True, True, True, True, True, True, False, False, True, False),
            )
            function_acl = connection.exec_driver_sql("""
                SELECT p.proname,pg_catalog.pg_get_userbyid(p.proowner),
                       has_function_privilege('app_runtime',p.oid,'EXECUTE'),
                       has_function_privilege('migration_owner',p.oid,'EXECUTE'),
                       EXISTS (
                           SELECT 1 FROM pg_catalog.aclexplode(
                               COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
                           ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                       ) AS public_execute
                FROM pg_catalog.pg_proc p
                WHERE p.oid IN (
                    'vervfy_b2.reserve_track_artwork(uuid,text,bigint,text,text)'::regprocedure,
                    'vervfy_b2.get_track_artwork(text)'::regprocedure,
                    'vervfy_b2.reset_track_artwork(text)'::regprocedure,
                    'vervfy_b2.guard_artwork_link()'::regprocedure
                )
                ORDER BY p.proname
            """).all()
            self.assertEqual(
                [tuple(row) for row in function_acl],
                [
                    ("get_track_artwork", "vervfy_storage_lifecycle_owner", True, False, False),
                    ("guard_artwork_link", "vervfy_storage_lifecycle_owner", False, False, False),
                    ("reserve_track_artwork", "vervfy_storage_lifecycle_owner", True, False, False),
                    ("reset_track_artwork", "vervfy_storage_lifecycle_owner", True, False, False),
                ],
            )
            for mime in ("image/jpeg", "image/png", "image/webp", "image/avif"):
                self.assertIn(
                    mime,
                    connection.exec_driver_sql("""
                        SELECT pg_catalog.pg_get_constraintdef(oid)
                        FROM pg_catalog.pg_constraint
                        WHERE conrelid='vervfy_b2.objects'::regclass
                          AND conname='b2_object_content_type'
                    """).scalar_one(),
                )

        # A different tenant cannot reserve artwork for someone else's track.
        with self.migration_owner.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            connection.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=true WHERE id=1"
            )
            connection.exec_driver_sql("RESET ROLE")
        runtime = sa.create_engine(self.url.set(username="app_runtime"))
        with runtime.begin() as connection:
            connection.exec_driver_sql(
                "SELECT set_config('app.current_user_id','b',true)"
            )
            with self.assertRaises(DBAPIError) as denied, connection.begin_nested():
                connection.execute(sa.text("""
                    SELECT vervfy_b2.reserve_track_artwork(
                        :id,'embedded',1,:digest,'image/png')
                """), {"id": uuid.uuid4(), "digest": "a" * 64})
            self.assertEqual(denied.exception.orig.sqlstate, "42501")
        # Runtime has procedure access, never table access.
        with runtime.begin() as connection:
            connection.exec_driver_sql(
                "SELECT set_config('app.current_user_id','a',true)"
            )
            with self.assertRaises(DBAPIError), connection.begin_nested():
                connection.exec_driver_sql(
                    "SELECT * FROM vervfy_b2.artwork_objects"
                )

        # With 4096 shared Supabase bytes already retained, a shared cap of 4097
        # allows exactly one concurrent one-byte artwork allocation.
        with self.migration_owner.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            used = connection.exec_driver_sql("""
                SELECT (SELECT coalesce(sum(reserved_bytes),0)
                          FROM vervfy_storage.objects)
                     + (SELECT coalesce(sum(size),0) FROM vervfy_b2.objects)
            """).scalar_one()
            connection.execute(sa.text(
                "UPDATE vervfy_storage.quota_policy SET total_limit_bytes=:cap WHERE id=1",
            ), {"cap": int(used) + 1})
            connection.exec_driver_sql("RESET ROLE")
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            connection.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=true WHERE id=1"
            )
            connection.exec_driver_sql("RESET ROLE")

        barrier = threading.Barrier(2)

        def reserve_artwork(owner, track):
            connection = runtime.connect()
            try:
                with connection.begin():
                    connection.execute(sa.text(
                        "SELECT set_config('app.current_user_id',:owner,true)",
                    ), {"owner": owner})
                    barrier.wait(timeout=10)
                    object_id = connection.execute(sa.text("""
                        SELECT vervfy_b2.reserve_track_artwork(
                            :id,:track,1,:digest,'image/png')
                    """), {
                        "id": uuid.uuid4(), "track": track, "digest": "b" * 64,
                    }).scalar_one()
                return (True, owner, track, object_id)
            except DBAPIError as exc:
                return (False, owner, track, getattr(exc.orig, "sqlstate", None))
            finally:
                connection.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(reserve_artwork, ("a", "b"), ("embedded", "track-b")))
        self.assertEqual(sorted(outcome[0] for outcome in outcomes), [False, True])
        rejected = next(outcome for outcome in outcomes if not outcome[0])
        self.assertEqual(rejected[3], "54000")
        accepted = next(outcome for outcome in outcomes if outcome[0])
        owner, track, object_id = accepted[1:]

        # The winning tenant alone sees the mapping after exact ready-state
        # transition. The other tenant sees no artwork for that track.
        with runtime.begin() as connection:
            connection.execute(sa.text(
                "SELECT set_config('app.current_user_id',:owner,true)",
            ), {"owner": owner})
            connection.execute(sa.text(
                "SELECT vervfy_b2.mark_object_ready(:id,'art-v1')"
            ), {"id": object_id})
            own = connection.execute(sa.text(
                "SELECT * FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track}).mappings().one()
            self.assertEqual((own["id"], own["content_type"]), (object_id, "image/png"))
        other = "b" if owner == "a" else "a"
        with runtime.begin() as connection:
            connection.execute(sa.text(
                "SELECT set_config('app.current_user_id',:owner,true)",
            ), {"owner": other})
            self.assertIsNone(connection.execute(sa.text(
                "SELECT * FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track}).mappings().one_or_none())

            with self.assertRaises(DBAPIError) as denied, connection.begin_nested():
                connection.execute(sa.text(
                    "SELECT vervfy_b2.reset_track_artwork(:track)"
                ), {"track": track})
            self.assertEqual(denied.exception.orig.sqlstate, "42501")

        # Restore the disposable shared cap and prove the existing audio
        # reservation/mapping path still accepts audio after adding image types.
        with self.migration_owner.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            connection.exec_driver_sql(
                "UPDATE vervfy_storage.quota_policy SET total_limit_bytes=10737418240 WHERE id=1"
            )
            connection.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=true WHERE id=1"
            )
            connection.exec_driver_sql("RESET ROLE")

        # Replacement is append-only: a held revision leaves the old ready image
        # visible, a ready revision becomes current, and reset adds a tombstone.
        replacement_id = uuid.uuid4()
        with runtime.begin() as connection:
            connection.execute(sa.text(
                "SELECT set_config('app.current_user_id',:owner,true)",
            ), {"owner": owner})
            connection.execute(sa.text("""
                SELECT vervfy_b2.reserve_track_artwork(
                    :id,:track,1,:digest,'image/png')
            """), {"id": replacement_id, "track": track, "digest": "d" * 64})
            current = connection.execute(sa.text(
                "SELECT * FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track}).mappings().one()
            self.assertEqual(current["id"], object_id)
            connection.execute(sa.text(
                "SELECT vervfy_b2.mark_object_ready(:id,'art-v2')"
            ), {"id": replacement_id})
            current = connection.execute(sa.text(
                "SELECT * FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track}).mappings().one()
            self.assertEqual(current["id"], replacement_id)
            connection.execute(sa.text(
                "SELECT vervfy_b2.reset_track_artwork(:track)"
            ), {"track": track})
            self.assertIsNone(connection.execute(sa.text(
                "SELECT * FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track}).mappings().one_or_none())
        with self.migration_owner.begin() as connection:
            # FORCE RLS also applies to the table owner. Inspect history through
            # the narrowly granted lifecycle role so the count reflects the
            # tenant-scoped rows instead of an RLS-filtered zero.
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.execute(sa.text(
                "SELECT set_config('app.current_user_id',:owner,true)"
            ), {"owner": owner})
            retained = connection.execute(sa.text("""
                SELECT count(*) FROM vervfy_b2.objects
                WHERE id IN (:first,:second)
            """), {"first": object_id, "second": replacement_id}).scalar_one()
            history = connection.execute(sa.text("""
                SELECT count(revision) FROM vervfy_b2.artwork_objects
                WHERE owner=:owner AND track_id=:track
            """), {"owner": owner, "track": track}).scalar_one()
            self.assertEqual(retained, 2)
            self.assertEqual(history, 3)

        with runtime.begin() as connection:
            connection.exec_driver_sql(
                "SELECT set_config('app.current_user_id','a',true)"
            )
            audio_id = connection.execute(sa.text("""
                SELECT vervfy_b2.reserve_track_object(
                    :id,'embedded',3,:digest,'audio/mpeg')
            """), {"id": uuid.uuid4(), "digest": "c" * 64}).scalar_one()
            connection.execute(sa.text(
                "SELECT vervfy_b2.mark_object_ready(:id,'audio-v1')"
            ), {"id": audio_id})
            audio = connection.execute(sa.text(
                "SELECT * FROM vervfy_b2.get_track_object('embedded')"
            )).mappings().one()
            self.assertEqual((audio["id"], audio["content_type"]), (audio_id, "audio/mpeg"))
        with self.migration_owner.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            connection.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=false WHERE id=1"
            )
            connection.exec_driver_sql("RESET ROLE")
        runtime.dispose()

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



class TestB2AccountDeletionPostgres(unittest.TestCase):
    """Run 0057 against a disposable full-chain database and synthetic accounts."""

    migration_target = "0056_managed_storage_cleanup_gate"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        from alembic import command
        from alembic.config import Config

        fixtures.StagingPostgresTests.setUpClass.__func__(cls)

        # The shared staging fixture builds the application schema as
        # migration_owner. For this isolated 0057 test, model production's
        # direct migration login owning the exact trigger targets and B2 schema.
        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE public.alembic_version NO FORCE ROW LEVEL SECURITY"
            )
            connection.exec_driver_sql(
                "ALTER TABLE public.alembic_version DISABLE ROW LEVEL SECURITY"
            )
            connection.exec_driver_sql("""
                CREATE ROLE vervfy_b2_deletion_owner NOLOGIN NOINHERIT
                    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
            """)
            connection.exec_driver_sql("""
                CREATE ROLE b2_deletion_worker LOGIN NOINHERIT
                    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
            """)
            connection.exec_driver_sql("""
                ALTER ROLE vervfy_prod_migrator LOGIN NOINHERIT
                    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
            """)
            connection.exec_driver_sql(
                "ALTER ROLE vervfy_prod_migrator IN DATABASE postgres SET search_path TO public"
            )
            connection.exec_driver_sql("""
                GRANT vervfy_b2_deletion_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO vervfy_b2_deletion_owner"
            )
            connection.exec_driver_sql(
                "ALTER SCHEMA vervfy_b2 OWNER TO vervfy_prod_migrator"
            )
            for table in (
                "public.alembic_version",
                "public.users",
                "vervfy_b2.objects",
                "vervfy_b2.track_objects",
                "vervfy_b2.artwork_objects",
            ):
                connection.exec_driver_sql(
                    f"ALTER TABLE {table} OWNER TO vervfy_prod_migrator"
                )

        cls.deletion_migrator_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        with cls.engine.connect() as superuser_probe:
            superuser_state = superuser_probe.exec_driver_sql("""
                SELECT current_database(),
                       (SELECT array_agg(version_num) FROM public.alembic_version),
                       pg_catalog.pg_get_userbyid(c.relowner),
                       c.relrowsecurity,c.relforcerowsecurity
                FROM pg_catalog.pg_class AS c
                WHERE c.oid='public.alembic_version'::regclass
            """).one()
        probe_engine = sa.create_engine(cls.deletion_migrator_url)
        cls.addClassCleanup(probe_engine.dispose)
        with probe_engine.connect() as probe:
            migration_identity = probe.exec_driver_sql("""
                SELECT current_database(),session_user,current_user,
                       current_setting('search_path'),
                       has_schema_privilege(current_user,'public','USAGE'),
                       has_table_privilege(current_user,'public.alembic_version','SELECT'),
                       pg_catalog.pg_get_userbyid(c.relowner),
                       c.relrowsecurity,c.relforcerowsecurity,
                       to_regclass('public.alembic_version')::text,
                       (SELECT array_agg(version_num) FROM public.alembic_version)
                FROM pg_catalog.pg_class AS c
                WHERE c.oid='public.alembic_version'::regclass
            """).one()
        if tuple(migration_identity)[1:] != (
            "vervfy_prod_migrator", "vervfy_prod_migrator", "public", True, True,
            "vervfy_prod_migrator", False, False, "alembic_version",
            ["0056_managed_storage_cleanup_gate"],
        ):
            raise AssertionError(
                "0057 migration login does not see the expected 0056 state; "
                f"superuser={superuser_state!r}, migrator={migration_identity!r}"
            )
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": cls.deletion_migrator_url,
                "MIGRATION_DATABASE_URL": cls.deletion_migrator_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0057_b2_account_deletion_outbox",
            )

        from storage_namespace import NamespaceBinding, initialize_namespace

        cls.binding = NamespaceBinding(
            uuid.UUID("b2a00000-0000-4000-8000-000000000057"),
            "disposable-test",
            "https://vervfy.invalid",
            "synthetic",
        )
        with cls.engine.begin() as connection:
            initialize_namespace(connection, cls.binding)
            initialize_namespace(connection, cls.binding)

    def test_account_delete_snapshots_ready_and_held_objects_atomically(self):
        ready_id = uuid.uuid4()
        held_id = uuid.uuid4()
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES
                    (:ready,'a',4096,:digest,'ready','b2-version-ready','audio/mpeg'),
                    (:held,'a',2048,:digest,'held',NULL,'audio/mpeg')
            """), {
                "ready": ready_id,
                "held": held_id,
                "digest": "a" * 64,
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id)
                VALUES ('a','embedded',:ready)
            """), {"ready": ready_id})
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id)
                VALUES ('a','embedded',:held)
            """), {"held": held_id})
            connection.exec_driver_sql("DELETE FROM public.users WHERE id='a'")

            request = connection.execute(sa.text("""
                SELECT id,status FROM vervfy_b2.account_deletion_requests
                WHERE owner='a'
            """)).one()
            self.assertEqual(request.status, "pending")
            items = connection.execute(sa.text("""
                SELECT object_id,object_key,provider_version_id,size,
                       source_state,status
                FROM vervfy_b2.account_deletion_items
                WHERE request_id=:request_id ORDER BY object_id
            """), {"request_id": request.id}).all()
            by_id = {row.object_id: row for row in items}
            self.assertEqual(set(by_id), {ready_id, held_id})
            self.assertEqual(
                (
                    by_id[ready_id].object_key,
                    by_id[ready_id].provider_version_id,
                    by_id[ready_id].source_state,
                    by_id[ready_id].status,
                ),
                (f"media/{ready_id}", "b2-version-ready", "ready", "pending"),
            )
            self.assertEqual(
                (
                    by_id[held_id].object_key,
                    by_id[held_id].provider_version_id,
                    by_id[held_id].source_state,
                    by_id[held_id].status,
                ),
                (f"media/{held_id}", None, "held", "held"),
            )
            self.assertFalse(connection.execute(sa.text("""
                SELECT enabled FROM vervfy_b2.account_deletion_gate
                WHERE singleton
            """)).scalar_one())

        # The account is gone, so a late object insert for it must be rejected.
        with self.engine.begin() as connection:
            with self.assertRaises(DBAPIError), connection.begin_nested():
                connection.execute(sa.text("""
                    INSERT INTO vervfy_b2.objects(
                        id,owner,size,digest,state,version,content_type
                    ) VALUES (:id,'a',1024,:digest,'held',NULL,'audio/mpeg')
                """), {"id": uuid.uuid4(), "digest": "b" * 64})

    def test_outbox_creation_rolls_back_with_account_delete(self):
        object_id = uuid.uuid4()
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES (:id,'b',1024,:digest,'ready','b2-version-rollback','audio/mpeg')
            """), {"id": object_id, "digest": "c" * 64})

        connection = self.engine.connect()
        transaction = connection.begin()
        try:
            connection.exec_driver_sql("DELETE FROM public.users WHERE id='b'")
            self.assertEqual(
                connection.execute(sa.text("""
                    SELECT count(*) FROM vervfy_b2.account_deletion_requests
                    WHERE owner='b'
                """)).scalar_one(),
                1,
            )
            transaction.rollback()
        finally:
            connection.close()

        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(sa.text(
                    "SELECT count(*) FROM public.users WHERE id='b'"
                )).scalar_one(),
                1,
            )
            self.assertEqual(
                connection.execute(sa.text("""
                    SELECT count(*) FROM vervfy_b2.account_deletion_requests
                    WHERE owner='b'
                """)).scalar_one(),
                0,
            )
            self.assertEqual(
                connection.execute(sa.text("""
                    SELECT count(*) FROM vervfy_b2.account_deletion_items
                    WHERE object_id=:id
                """), {"id": object_id}).scalar_one(),
                0,
            )

    def test_concurrent_object_insert_is_snapshotted_or_rejected(self):
        import concurrent.futures
        import threading

        object_id = uuid.uuid4()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES ('race-user','race-user','race-user','synthetic-hash',1)
            """)

        barrier = threading.Barrier(2)

        def insert_object():
            try:
                with self.engine.begin() as connection:
                    barrier.wait(timeout=10)
                    connection.execute(sa.text("""
                        INSERT INTO vervfy_b2.objects(
                            id,owner,size,digest,state,version,content_type
                        ) VALUES (
                            :id,'race-user',1024,:digest,'ready',
                            'b2-race-version','audio/mpeg'
                        )
                    """), {"id": object_id, "digest": "d" * 64})
                return "inserted"
            except DBAPIError:
                return "rejected"

        def delete_account():
            with self.engine.begin() as connection:
                barrier.wait(timeout=10)
                connection.exec_driver_sql(
                    "DELETE FROM public.users WHERE id='race-user'"
                )
            return "deleted"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            insert_future = pool.submit(insert_object)
            delete_future = pool.submit(delete_account)
            insert_result = insert_future.result(timeout=20)
            self.assertEqual(delete_future.result(timeout=20), "deleted")

        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(sa.text(
                    "SELECT count(*) FROM public.users WHERE id='race-user'"
                )).scalar_one(),
                0,
            )
            object_count = connection.execute(sa.text("""
                SELECT count(*) FROM vervfy_b2.objects WHERE id=:id
            """), {"id": object_id}).scalar_one()
            item_count = connection.execute(sa.text("""
                SELECT count(*) FROM vervfy_b2.account_deletion_items
                WHERE object_id=:id
            """), {"id": object_id}).scalar_one()
            self.assertEqual(insert_result, "inserted" if object_count else "rejected")
            self.assertEqual(object_count, item_count)

    def test_worker_and_runtime_have_no_direct_outbox_table_access(self):
        with self.engine.connect() as connection:
            for role in ("app_runtime", "b2_deletion_worker",
                         "vervfy_storage_lifecycle_owner"):
                self.assertFalse(connection.execute(sa.text("""
                    SELECT has_table_privilege(
                        :role,'vervfy_b2.account_deletion_requests','SELECT'
                    ) OR has_table_privilege(
                        :role,'vervfy_b2.account_deletion_items','SELECT'
                    )
                """), {"role": role}).scalar_one(), role)


if __name__ == "__main__":
    unittest.main()
