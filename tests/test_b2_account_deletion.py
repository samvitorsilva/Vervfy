"""Disposable PostgreSQL coverage for the B2 account-deletion outbox."""

from __future__ import annotations

import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import test_staging_migrations as fixtures


class B2AccountDeletionPostgresTests(unittest.TestCase):
    """Run 0057 against a disposable full-chain database and synthetic accounts."""

    migration_target = "0056_managed_storage_cleanup_gate"

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)

        # The shared staging fixture builds the application schema as
        # migration_owner. For this isolated 0057 test, model production's
        # direct migration login owning the exact trigger targets and B2 schema.
        with cls.engine.begin() as connection:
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
            connection.exec_driver_sql("""
                GRANT vervfy_b2_deletion_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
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
        with patch.dict(
            os.environ,
            {
                "VERVFY_ENVIRONMENT": "staging",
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
