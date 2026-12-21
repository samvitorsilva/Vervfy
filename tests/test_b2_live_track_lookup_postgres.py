"""0054 B2 track lookup regression checks on disposable PostgreSQL."""

import uuid
import unittest

import sqlalchemy as sa
import test_staging_migrations as fixtures


class LiveB2TrackLookupPostgresTests(unittest.TestCase):
    """Exercise the installed SECURITY DEFINER function with runtime grants."""

    migration_target = "0054_b2_track_lookup_requires_live_track"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.runtime = sa.create_engine(cls.url.set(username="app_runtime"))
        cls.addClassCleanup(cls.runtime.dispose)

    def test_live_deleted_cross_account_and_retained_mapping(self):
        object_id = uuid.uuid4()
        with self.engine.begin() as conn:
            conn.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            conn.exec_driver_sql("UPDATE vervfy_b2.policy SET enabled=true WHERE id=1")
            conn.execute(sa.text("""
                INSERT INTO vervfy_b2.objects
                    (id,owner,size,digest,state,version,content_type)
                VALUES (:id,'a',10,:digest,'ready','v1','audio/mpeg')
            """), {"id": object_id, "digest": "a" * 64})
            conn.execute(sa.text("""
                INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id)
                VALUES ('a','embedded',:id)
            """), {"id": object_id})
            conn.exec_driver_sql("RESET ROLE")

        with self.runtime.begin() as conn:
            conn.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
            row = conn.execute(sa.text(
                "SELECT id FROM vervfy_b2.get_track_object('embedded')"
            )).scalar_one()
            self.assertEqual(row, object_id)

        with self.runtime.begin() as conn:
            conn.exec_driver_sql("SELECT set_config('app.current_user_id','b',true)")
            self.assertIsNone(conn.execute(sa.text(
                "SELECT id FROM vervfy_b2.get_track_object('embedded')"
            )).scalar_one_or_none())
            self.assertIsNone(conn.execute(sa.text(
                "SELECT id FROM vervfy_b2.get_track_object('track-b')"
            )).scalar_one_or_none())

        # Track deletion leaves the append-only B2 mapping intact, but lookup
        # no longer returns its object.
        with self.engine.begin() as conn:
            conn.execute(sa.text(
                "DELETE FROM public.tracks WHERE id='embedded' AND user_id='a'"
            ))
            self.assertEqual(conn.execute(sa.text(
                "SELECT count(*) FROM vervfy_b2.track_objects "
                "WHERE owner='a' AND track_id='embedded' AND object_id=:id"
            ), {"id": object_id}).scalar_one(), 1)

        with self.runtime.begin() as conn:
            conn.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
            self.assertIsNone(conn.execute(sa.text(
                "SELECT id FROM vervfy_b2.get_track_object('embedded')"
            )).scalar_one_or_none())

        with self.engine.connect() as conn:
            self.assertEqual(
                conn.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one(),
                "0054_b2_track_lookup_requires_live_track",
            )
            attrs = conn.execute(sa.text("""
                SELECT owner.rolname, p.prosecdef, p.provolatile,
                       p.proconfig,
                       pg_catalog.has_function_privilege(
                           'app_runtime', p.oid, 'EXECUTE'
                       ) AS runtime_execute,
                       EXISTS (
                           SELECT 1 FROM pg_catalog.aclexplode(
                               COALESCE(p.proacl,
                                   pg_catalog.acldefault('f',p.proowner))
                           ) acl WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
                       ) AS public_execute,
                       pg_catalog.has_schema_privilege(
                           'vervfy_storage_lifecycle_owner','vervfy_b2','CREATE'
                       ) AS owner_create
                FROM pg_catalog.pg_proc p
                JOIN pg_catalog.pg_roles owner ON owner.oid=p.proowner
                WHERE p.oid='vervfy_b2.get_track_object(text)'::regprocedure
            """)).one()
            self.assertEqual(attrs.rolname, "vervfy_storage_lifecycle_owner")
            self.assertTrue(attrs.prosecdef)
            self.assertEqual(attrs.provolatile, "s")
            self.assertIn("search_path=pg_catalog, pg_temp", attrs.proconfig)
            self.assertTrue(attrs.runtime_execute)
            self.assertFalse(attrs.public_execute)
            self.assertFalse(attrs.owner_create)

            from scripts.production_migration import _verify_b2_track_lookup_postflight

            _verify_b2_track_lookup_postflight(conn)


if __name__ == "__main__":
    unittest.main()
