"""Guard and disposable PostgreSQL tests for the forward-only B2 migration."""

from __future__ import annotations

import concurrent.futures
import os
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from migration_snapshot import copy_migration_snapshot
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
        with self.assertRaisesRegex(
            runner.B2MigrationBlocked, "reviewed 0040 revision"
        ):
            runner.validate_b2_migration_chain()
        with tempfile.TemporaryDirectory(
            prefix="vervfy-b2-runner-history-test-"
        ) as directory:
            root = Path(directory)
            copy_migration_snapshot(
                core.ROOT, root, "0062_b2_deletion_all_accounts"
            )
            with patch.object(core, "ROOT", root):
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
        history_root = cls.root / "supported-history"
        copy_migration_snapshot(
            core.ROOT, history_root, "0062_b2_deletion_all_accounts"
        )
        shutil.copyfile(core.ROOT / "alembic/env.py", history_root / "alembic/env.py")
        root_patch = patch.object(core, "ROOT", history_root)
        root_patch.start()
        cls.addClassCleanup(root_patch.stop)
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
