"""Disposable PostgreSQL coverage for the B2 account-deletion outbox."""

from __future__ import annotations

import os
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]
CHAIN_HEAD = "0057_b2_account_deletion_outbox"

import sys
sys.path.insert(0, str(ROOT / "tests"))
import test_staging_migrations as fixtures


class B2AccountDeletionOutboxPostgresTests(unittest.TestCase):
    """Run 0057 as its intended login against an isolated PostgreSQL cluster."""

    migration_target = "head"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)

        # The shared staging fixture provisions the same non-login migration
        # placeholder used by earlier migrations. Convert it only inside this
        # disposable cluster to the direct login/ownership contract required
        # by 0057. Production roles are never touched.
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
            connection.exec_driver_sql(
                "GRANT CREATE ON DATABASE postgres TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "GRANT USAGE,CREATE ON SCHEMA public TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql("""
                GRANT vervfy_b2_deletion_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql("""
                GRANT vervfy_storage_lifecycle_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            connection.exec_driver_sql("""
                UPDATE pg_catalog.pg_auth_members
                SET grantor='postgres'::regrole
                WHERE roleid='vervfy_storage_lifecycle_owner'::regrole
                  AND member='vervfy_prod_migrator'::regrole
            """)
            connection.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO vervfy_b2_deletion_owner"
            )
            connection.exec_driver_sql(
                "ALTER SCHEMA vervfy_b2 OWNER TO vervfy_prod_migrator"
            )
            for table in ("objects", "track_objects", "artwork_objects"):
                connection.exec_driver_sql(
                    f"ALTER TABLE vervfy_b2.{table} OWNER TO vervfy_prod_migrator"
                )
            connection.exec_driver_sql(
                "ALTER TABLE public.users OWNER TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA public FROM vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "REVOKE CREATE ON DATABASE postgres FROM vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "GRANT SELECT,INSERT,UPDATE,DELETE ON public.alembic_version "
                "TO vervfy_prod_migrator"
            )

            # Reproduce the production migration-login contract. Earlier
            # staging migrations ran as migration_owner, so their original
            # alembic_version policy targets the wrong role for 0057.
            connection.exec_driver_sql(
                "ALTER TABLE public.alembic_version "
                "OWNER TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "DROP POLICY alembic_version_migration_access "
                "ON public.alembic_version"
            )
            connection.exec_driver_sql("""
                CREATE POLICY alembic_version_migration_access
                ON public.alembic_version
                FOR ALL TO vervfy_prod_migrator
                USING (true)
                WITH CHECK (true)
            """)
            connection.exec_driver_sql(
                "GRANT SELECT,INSERT,UPDATE,DELETE "
                "ON public.alembic_version TO vervfy_prod_migrator"
            )
            print("ALEMBIC TABLE SECURITY:", connection.execute(sa.text("""
                SELECT
                    c.relowner::regrole::text AS owner,
                    c.relrowsecurity,
                    c.relforcerowsecurity,
                    has_table_privilege(
                        'vervfy_prod_migrator',
                        'public.alembic_version',
                        'SELECT'
                    ) AS migrator_select,
                    has_schema_privilege(
                        'vervfy_prod_migrator',
                        'public',
                        'USAGE'
                    ) AS migrator_schema_usage,
                    (SELECT count(*) FROM public.alembic_version)
                        AS bootstrap_row_count,
                    (SELECT count(*)
                       FROM pg_catalog.pg_policies
                      WHERE schemaname='public'
                        AND tablename='alembic_version')
                        AS policy_count
                FROM pg_catalog.pg_class c
                WHERE c.oid='public.alembic_version'::regclass
            """)).one())

            print("ALEMBIC RLS POLICY:", connection.execute(sa.text("""
                SELECT
                    policyname,
                    permissive,
                    roles,
                    cmd,
                    qual,
                    with_check
                FROM pg_catalog.pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'alembic_version'
            """)).all())

            # Simulate the separate DBA prerequisite stage. The migrator
            # itself must not own the lifecycle schema or grant these rights.
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_storage "
                "TO vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "GRANT DELETE ON vervfy_storage.recording_claims "
                "TO vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "GRANT USAGE ON SCHEMA vervfy_storage TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "GRANT TRIGGER ON TABLE vervfy_storage.objects TO vervfy_prod_migrator"
            )

        cls.migrator_engine = sa.create_engine(
            cls.url.set(username="vervfy_prod_migrator")
        )
        cls.addClassCleanup(cls.migrator_engine.dispose)
        migration_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        with cls.engine.connect() as connection:
            print("BOOTSTRAP DIAGNOSTICS:", connection.execute(sa.text("""
                SELECT
                    current_database(),
                    session_user,
                    to_regclass('public.alembic_version'),
                    (SELECT array_agg(version_num)
                       FROM public.alembic_version),
                    (SELECT pg_catalog.pg_get_userbyid(relowner)
                       FROM pg_catalog.pg_class
                      WHERE oid='public.alembic_version'::regclass)
            """)).one())

        with cls.migrator_engine.connect() as connection:
            print("MIGRATOR DIAGNOSTICS:", connection.execute(sa.text("""
                SELECT
                    current_database(),
                    session_user,
                    current_user,
                    current_schema(),
                    current_setting('search_path'),
                    to_regclass('public.alembic_version'),
                    to_regclass('alembic_version'),
                    (SELECT version_num FROM public.alembic_version)
            """)).one())

        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": migration_url,
                "MIGRATION_DATABASE_URL": migration_url,
            },
        ):
            command.upgrade(Config(str(ROOT / "alembic.ini")), CHAIN_HEAD)

        # The lifecycle namespace is deployment-provisioned in production.
        # Seed a disposable, non-cleanup-enabled binding for this isolated test DB.
        with cls.engine.begin() as connection:
            connection.exec_driver_sql("""
                INSERT INTO vervfy_storage.namespaces(
                    id,namespace_id,environment,endpoint,bucket
                ) VALUES (
                    1,'11111111-1111-4111-8111-111111111111',
                    'test','https://storage.test.invalid','test-bucket'
                )
            """)

        # Simulate the DBA postflight: remove temporary migration grants while
        # retaining the 0046 SET membership and the lifecycle owner's claim DELETE.
        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA vervfy_storage "
                "FROM vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "REVOKE USAGE ON SCHEMA vervfy_storage FROM vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "REVOKE TRIGGER ON TABLE vervfy_storage.objects "
                "FROM vervfy_prod_migrator"
            )
            privileges = connection.execute(sa.text("""
                SELECT
                  has_schema_privilege(
                    'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
                  ),
                  has_table_privilege(
                    'vervfy_storage_lifecycle_owner',
                    'vervfy_storage.recording_claims','DELETE'
                  ),
                  has_schema_privilege(
                    'vervfy_prod_migrator','vervfy_storage','USAGE'
                  ),
                  has_table_privilege(
                    'vervfy_prod_migrator','vervfy_storage.objects','TRIGGER'
                  ),
                  pg_catalog.pg_has_role(
                    'vervfy_prod_migrator',
                    'vervfy_storage_lifecycle_owner','SET'
                  )
            """)).one()
            if tuple(privileges) != (False, True, False, False, True):
                raise AssertionError(
                    "0057 lifecycle privilege postflight did not match "
                    "(CREATE, DELETE, USAGE, TRIGGER, SET)=(false,true,false,false,true)"
                )

        with cls.engine.connect() as connection:
            revision = connection.exec_driver_sql(
                "SELECT version_num FROM public.alembic_version"
            ).scalar_one()
            if revision != CHAIN_HEAD:
                raise AssertionError(f"Expected {CHAIN_HEAD}, got {revision}")

    def setUp(self):
        self.connection = self.engine.connect()
        self.addCleanup(self.connection.close)
        self.transaction = self.connection.begin()
        self.addCleanup(self._rollback_transaction)

    def _rollback_transaction(self):
        if self.transaction.is_active:
            self.transaction.rollback()

    def _delete_account(self, owner):
        self.connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
        self.connection.execute(
            sa.text("SELECT set_config('app.current_user_id',:owner,true)"),
            {"owner": owner},
        )
        self.connection.execute(
            sa.text(
                "SELECT vervfy_storage.queue_account_storage_cleanup(:owner)"
            ),
            {"owner": owner},
        )
        self.connection.execute(
            sa.text(
                "SELECT vervfy_storage.delete_account_recording_claims(:owner)"
            ),
            {"owner": owner},
        )
        self.connection.execute(
            sa.text("DELETE FROM public.users WHERE id=:owner"),
            {"owner": owner},
        )
        self.connection.exec_driver_sql("RESET ROLE")

    def _create_test_owner(self):
        """Create a unique synthetic tenant for tests that commit deletion."""
        owner = uuid.uuid4().hex
        username = f"test-{owner[:16]}"
        with self.engine.begin() as connection:
            connection.execute(
                sa.text("""
                    INSERT INTO public.users(
                        id,username,username_key,password_hash,created_at
                    ) VALUES (:id,:username,:username,'test-hash',1)
                """),
                {"id": owner, "username": username},
            )
        return owner

    def _insert_object(
        self, object_id, *, owner="a", state="ready", version="b2-version-1"
    ):
        self.connection.execute(
            sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES (
                    :id,:owner,1024,:digest,:state,:version,'audio/mpeg'
                )
            """),
            {
                "id": object_id,
                "owner": owner,
                "digest": "a" * 64,
                "state": state,
                "version": version if state == "ready" else None,
            },
        )

    def _insert_storage_object(self, object_id, *, owner="a", state="ready"):
        self.connection.execute(
            sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reserved_bytes,reservation_token,upload_verified
                ) VALUES (
                    :id,1,:owner,:path,'audio','managed',:state,1024,:token,:verified
                )
            """),
            {
                "id": object_id,
                "owner": owner,
                "path": f"test/{object_id}.mp3",
                "state": state,
                "token": uuid.uuid4(),
                "verified": state == "ready",
            },
        )

    def _wait_for_backend_lock_wait(self, pid, finished, timeout=5):
        """Wait until a concurrent statement is observably blocked on a lock."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not finished.is_set():
            with self.engine.connect() as observer:
                waiting = observer.execute(
                    sa.text("""
                        SELECT wait_event_type='Lock'
                        FROM pg_catalog.pg_stat_activity
                        WHERE pid=:pid
                    """),
                    {"pid": pid},
                ).scalar_one_or_none()
            if waiting:
                return True
            time.sleep(0.01)
        return False

    def test_account_cleanup_queues_all_tenant_storage_objects(self):
        ready_orphan = uuid.uuid4()
        reserved_orphan = uuid.uuid4()
        self._insert_storage_object(ready_orphan, state="ready")
        self._insert_storage_object(reserved_orphan, state="reserved")
        self.connection.execute(
            sa.text("SELECT set_config('app.current_user_id','a',true)")
        )

        queued = self.connection.execute(
            sa.text(
                "SELECT vervfy_storage.queue_account_storage_cleanup('a')"
            )
        ).scalar_one()
        self.assertEqual(queued, 2)

        jobs = self.connection.execute(
            sa.text("""
                SELECT object_id,state FROM vervfy_storage.cleanup_jobs
                WHERE object_id IN (:ready,:reserved)
            """),
            {"ready": ready_orphan, "reserved": reserved_orphan},
        ).all()
        self.assertEqual(
            {row.object_id: row.state for row in jobs},
            {ready_orphan: "pending", reserved_orphan: "held"},
        )

    def test_supabase_insert_committing_before_delete_is_queued(self):
        owner = self._create_test_owner()
        object_id = uuid.uuid4()
        self._insert_storage_object(object_id, owner=owner, state="ready")
        started = threading.Event()
        finished = threading.Event()
        outcome = {}

        def delete_account():
            try:
                with self.engine.connect() as connection:
                    with connection.begin():
                        connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
                        connection.execute(
                            sa.text(
                                "SELECT set_config('app.current_user_id',:owner,true)"
                            ),
                            {"owner": owner},
                        )
                        # queue_account_storage_cleanup takes the tenant lock
                        # that must wait for the in-flight object insert. Signal
                        # immediately before entering it so the test can observe
                        # that lock wait and then commit the insert transaction.
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                        started.set()
                        connection.execute(
                            sa.text(
                                "SELECT vervfy_storage.queue_account_storage_cleanup(:owner)"
                            ),
                            {"owner": owner},
                        )
                        connection.execute(
                            sa.text(
                                "SELECT vervfy_storage.delete_account_recording_claims(:owner)"
                            ),
                            {"owner": owner},
                        )
                        connection.execute(
                            sa.text("DELETE FROM public.users WHERE id=:owner"),
                            {"owner": owner},
                        )
            except Exception as exc:
                outcome["error"] = exc
            finally:
                finished.set()

        thread = threading.Thread(target=delete_account, daemon=True)
        thread.start()
        self.assertTrue(
            started.wait(timeout=5),
            f"deletion thread failed before entering tenant-locking cleanup: {outcome.get('error')!r}",
        )
        self.assertTrue(
            self._wait_for_backend_lock_wait(outcome["pid"], finished),
            f"account deletion did not wait for the in-flight Supabase object insert: {outcome.get('error')!r}",
        )
        self.transaction.commit()
        self.assertTrue(finished.wait(timeout=5))
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome, repr(outcome.get("error")))

        with self.engine.connect() as connection:
            state = connection.execute(
                sa.text("""
                    SELECT state FROM vervfy_storage.cleanup_jobs
                    WHERE object_id=:object_id
                """),
                {"object_id": object_id},
            ).scalar_one()
            self.assertEqual(state, "pending")

    def test_supabase_insert_waiting_behind_delete_is_rejected(self):
        owner = self._create_test_owner()
        self._delete_account(owner)
        started = threading.Event()
        finished = threading.Event()
        outcome = {}

        def insert_object():
            try:
                with self.engine.connect() as connection:
                    with connection.begin():
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                        started.set()
                        connection.execute(
                            sa.text("""
                                INSERT INTO vervfy_storage.objects(
                                    id,namespace_id,tenant_id,path,kind,
                                    classification,state,reservation_token
                                ) VALUES (
                                    :id,1,:owner,:path,'audio','managed',
                                    'reserved',:token
                                )
                            """),
                            {
                                "id": uuid.uuid4(),
                                "owner": owner,
                                "path": f"test/{uuid.uuid4()}.mp3",
                                "token": uuid.uuid4(),
                            },
                        )
                outcome["inserted"] = True
            except Exception as exc:
                outcome["error"] = exc
            finally:
                finished.set()

        thread = threading.Thread(target=insert_object, daemon=True)
        thread.start()
        self.assertTrue(started.wait(timeout=5))
        self.assertTrue(
            self._wait_for_backend_lock_wait(outcome["pid"], finished),
            "Supabase object insert did not wait for account deletion",
        )
        self.transaction.commit()
        self.assertTrue(finished.wait(timeout=5))
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("inserted", outcome)
        self.assertIsInstance(outcome.get("error"), sa.exc.DBAPIError)

    def test_delete_snapshots_audio_artwork_orphans_and_held_objects_once(self):
        audio_and_artwork = uuid.uuid4()
        orphan_held = uuid.uuid4()
        self._insert_object(audio_and_artwork)
        self._insert_object(orphan_held, state="held", version=None)
        self.connection.execute(
            sa.text("""
                INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id)
                VALUES ('a','embedded',:id)
            """),
            {"id": audio_and_artwork},
        )
        self.connection.execute(
            sa.text("""
                INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id)
                VALUES ('a','embedded',:id)
            """),
            {"id": audio_and_artwork},
        )
        # A NULL artwork tombstone is history, not a provider object.
        self.connection.exec_driver_sql("""
            INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id)
            VALUES ('a','embedded',NULL)
        """)

        self._delete_account("a")

        request = self.connection.execute(
            sa.text("""
                SELECT id,status FROM vervfy_b2.account_deletion_requests
                WHERE owner='a'
            """)
        ).one()
        self.assertEqual(request.status, "held")
        items = self.connection.execute(
            sa.text("""
                SELECT object_id,object_key,provider_version_id,source_state,status
                FROM vervfy_b2.account_deletion_items
                WHERE request_id=:request_id ORDER BY object_id
            """),
            {"request_id": request.id},
        ).all()
        self.assertEqual(len(items), 2)
        by_id = {row.object_id: row for row in items}
        ready = by_id[audio_and_artwork]
        self.assertEqual(ready.object_key, f"media/{audio_and_artwork}")
        self.assertEqual(ready.provider_version_id, "b2-version-1")
        self.assertEqual((ready.source_state, ready.status), ("ready", "pending"))
        held = by_id[orphan_held]
        self.assertEqual(held.provider_version_id, None)
        self.assertEqual((held.source_state, held.status), ("held", "held"))
        # A worker cannot claim success without a timestamp proving that a
        # separate provider listing verified the exact object is absent.
        with self.assertRaises(sa.exc.DBAPIError), self.connection.begin_nested():
            self.connection.execute(
                sa.text("""
                    UPDATE vervfy_b2.account_deletion_items
                    SET status='done' WHERE object_id=:id
                """),
                {"id": audio_and_artwork},
            )
        # A previously ready object with unexpected provider state can be
        # held for manual review without losing its immutable identity.
        self.connection.execute(
            sa.text("""
                UPDATE vervfy_b2.account_deletion_items
                SET status='held',failure_code='manual_review'
                WHERE object_id=:id
            """),
            {"id": audio_and_artwork},
        )
        # Held allocations have no provider version and cannot enter the
        # automatic deletion state machine.
        with self.assertRaises(sa.exc.DBAPIError), self.connection.begin_nested():
            self.connection.execute(
                sa.text("""
                    UPDATE vervfy_b2.account_deletion_items
                    SET status='pending' WHERE object_id=:id
                """),
                {"id": orphan_held},
            )
        self.assertFalse(
            self.connection.exec_driver_sql(
                "SELECT EXISTS(SELECT 1 FROM public.users WHERE id='a')"
            ).scalar_one()
        )
        # A later B2 insert for the deleted owner must be rejected.
        with self.assertRaises(sa.exc.DBAPIError), self.connection.begin_nested():
            self.connection.execute(
                sa.text("""
                    INSERT INTO vervfy_b2.objects(
                        id,owner,size,digest,state,version,content_type
                    ) VALUES (:id,'a',512,:digest,'held',NULL,'audio/mpeg')
                """),
                {"id": uuid.uuid4(), "digest": "b" * 64},
            )

    def test_account_deletion_removes_tenant_recording_claim_metadata(self):
        # claim_recording is an internal lifecycle-owner capability; app_runtime
        # intentionally lost direct EXECUTE in 0045 and must not regain it.
        self.connection.exec_driver_sql(
            "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
        )
        self.connection.execute(
            sa.text("SELECT set_config('app.current_user_id','a',true)")
        )
        self.connection.execute(
            sa.text("""
                SELECT vervfy_storage.claim_recording(
                    :content,:title,:artist,123.0
                )
            """),
            {
                "content": "c" * 64,
                "title": "Private test title A",
                "artist": "Private test artist A",
            },
        )
        self.connection.execute(
            sa.text("""
                SELECT set_config('app.current_user_id','b',true)
            """)
        )
        self.connection.execute(
            sa.text("""
                SELECT vervfy_storage.claim_recording(
                    :content,:title,:artist,123.0
                )
            """),
            {
                "content": "d" * 64,
                "title": "Private test title B",
                "artist": "Private test artist B",
            },
        )
        self.connection.exec_driver_sql("RESET ROLE")

        self._delete_account("a")

        self.assertEqual(
            self.connection.execute(
                sa.text("""
                    SELECT count(*) FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a'
                """)
            ).scalar_one(),
            0,
        )
        self.assertEqual(
            self.connection.execute(
                sa.text("""
                    SELECT count(*) FROM vervfy_storage.recording_claims
                    WHERE tenant_id='b'
                """)
            ).scalar_one(),
            1,
        )

    def test_recording_claim_deletion_function_is_tenant_bound(self):
        self.connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
        self.connection.execute(
            sa.text("SELECT set_config('app.current_user_id','a',true)")
        )
        with self.assertRaises(sa.exc.DBAPIError), self.connection.begin_nested():
            self.connection.execute(
                sa.text(
                    "SELECT vervfy_storage.delete_account_recording_claims('b')"
                )
            )
        self.connection.exec_driver_sql("RESET ROLE")

    def test_account_without_b2_objects_creates_no_empty_request(self):
        self._delete_account("b")
        self.assertFalse(
            self.connection.exec_driver_sql("""
                SELECT EXISTS(
                    SELECT 1 FROM vervfy_b2.account_deletion_requests WHERE owner='b'
                )
            """).scalar_one()
        )

    def test_account_delete_and_outbox_are_atomic_on_rollback(self):
        object_id = uuid.uuid4()
        self._insert_object(object_id)
        self._delete_account("a")
        self.assertEqual(
            self.connection.execute(sa.text("""
                SELECT count(*) FROM vervfy_b2.account_deletion_items
            """)).scalar_one(),
            1,
        )
        self.transaction.rollback()
        with self.engine.connect() as connection:
            self.assertTrue(
                connection.exec_driver_sql(
                    "SELECT EXISTS(SELECT 1 FROM public.users WHERE id='a')"
                ).scalar_one()
            )
            self.assertFalse(
                connection.exec_driver_sql("""
                    SELECT EXISTS(
                        SELECT 1 FROM vervfy_b2.account_deletion_requests WHERE owner='a'
                    )
                """).scalar_one()
            )
            self.assertFalse(
                connection.exec_driver_sql("""
                    SELECT EXISTS(
                        SELECT 1 FROM vervfy_b2.account_deletion_items
                    )
                """).scalar_one()
            )

    def test_upload_committing_before_delete_is_included_in_snapshot(self):
        owner = self._create_test_owner()
        object_id = uuid.uuid4()
        self._insert_object(object_id, owner=owner)

        started = threading.Event()
        finished = threading.Event()
        outcome = {}

        def delete_account():
            try:
                with self.engine.connect() as connection:
                    with connection.begin():
                        connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
                        connection.execute(
                            sa.text(
                                "SELECT set_config('app.current_user_id',:owner,true)"
                            ),
                            {"owner": owner},
                        )
                        connection.execute(
                            sa.text(
                                "SELECT vervfy_storage.delete_account_recording_claims(:owner)"
                            ),
                            {"owner": owner},
                        )
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                        started.set()
                        connection.execute(
                            sa.text("DELETE FROM public.users WHERE id=:owner"),
                            {"owner": owner},
                        )
            except Exception as exc:
                outcome["error"] = exc
            finally:
                finished.set()

        thread = threading.Thread(target=delete_account, daemon=True)
        thread.start()
        self.assertTrue(started.wait(timeout=5))
        self.assertTrue(
            self._wait_for_backend_lock_wait(outcome["pid"], finished),
            "account deletion did not wait for the in-flight B2 insert lock",
        )

        # The insert transaction owns the advisory lock until this commit.
        self.transaction.commit()
        self.assertTrue(finished.wait(timeout=5))
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome, repr(outcome.get("error")))

        with self.engine.connect() as connection:
            item = connection.execute(
                sa.text("""
                    SELECT i.object_id,i.status
                    FROM vervfy_b2.account_deletion_items i
                    JOIN vervfy_b2.account_deletion_requests r
                      ON r.id=i.request_id
                    WHERE r.owner=:owner
                """),
                {"owner": owner},
            ).one()
            self.assertEqual(item.object_id, object_id)
            self.assertEqual(item.status, "pending")
            self.assertFalse(
                connection.execute(
                    sa.text("SELECT EXISTS(SELECT 1 FROM public.users WHERE id=:owner)"),
                    {"owner": owner},
                ).scalar_one()
            )

    def test_upload_waiting_behind_delete_is_rejected(self):
        owner = self._create_test_owner()
        self._delete_account(owner)
        started = threading.Event()
        finished = threading.Event()
        outcome = {}

        def insert_object():
            try:
                with self.engine.connect() as connection:
                    with connection.begin():
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                        started.set()
                        connection.execute(
                            sa.text("""
                                INSERT INTO vervfy_b2.objects(
                                    id,owner,size,digest,state,version,content_type
                                ) VALUES (
                                    :id,:owner,512,:digest,'held',NULL,'audio/mpeg'
                                )
                            """),
                            {"id": uuid.uuid4(), "owner": owner, "digest": "e" * 64},
                        )
                outcome["inserted"] = True
            except Exception as exc:
                outcome["error"] = exc
            finally:
                finished.set()

        thread = threading.Thread(target=insert_object, daemon=True)
        thread.start()
        self.assertTrue(started.wait(timeout=5))
        self.assertTrue(
            self._wait_for_backend_lock_wait(outcome["pid"], finished),
            "B2 insert did not wait for the in-flight account deletion lock",
        )

        # Deletion owns the same advisory lock until this commit. The waiting
        # insert must then observe that the account no longer exists.
        self.transaction.commit()
        self.assertTrue(finished.wait(timeout=5))
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("inserted", outcome)
        self.assertIsInstance(outcome.get("error"), sa.exc.DBAPIError)

        with self.engine.connect() as connection:
            self.assertFalse(
                connection.execute(
                    sa.text("""
                        SELECT EXISTS(
                            SELECT 1 FROM vervfy_b2.objects
                            WHERE owner=:owner
                        )
                    """),
                    {"owner": owner},
                ).scalar_one()
            )

    def test_gate_can_only_be_changed_by_migration_login(self):
        # The dedicated migration login is the only principal allowed to
        # activate the gate; the worker and application role cannot do so.
        with self.migrator_engine.begin() as connection:
            self.assertTrue(
                connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(true)"
                ).scalar_one()
            )
            # The setter's return value is the supported activation receipt;
            # the migration login has no direct gate-table read privilege.
            self.assertFalse(
                connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(false)"
                ).scalar_one()
            )

        with self.assertRaises(sa.exc.DBAPIError), self.connection.begin_nested():
            self.connection.exec_driver_sql("SET LOCAL ROLE b2_deletion_worker")
            self.connection.exec_driver_sql(
                "SELECT vervfy_b2.set_account_deletion_enabled(true)"
            )

    def test_gate_stays_closed_and_worker_has_no_direct_table_access(self):
        self.connection.exec_driver_sql(
            "SET LOCAL ROLE vervfy_b2_deletion_owner"
        )
        gate_enabled = self.connection.exec_driver_sql("""
            SELECT enabled FROM vervfy_b2.account_deletion_gate
            WHERE singleton
        """).scalar_one()
        self.connection.exec_driver_sql("RESET ROLE")
        self.assertFalse(gate_enabled)
        for table in (
            "account_deletion_gate",
            "account_deletion_requests",
            "account_deletion_items",
        ):
            self.assertFalse(
                self.connection.execute(
                    sa.text(
                        "SELECT has_table_privilege('b2_deletion_worker',:table,'SELECT') "
                        "OR has_table_privilege('b2_deletion_worker',:table,'INSERT') "
                        "OR has_table_privilege('b2_deletion_worker',:table,'UPDATE') "
                        "OR has_table_privilege('b2_deletion_worker',:table,'DELETE')"
                    ),
                    {"table": f"vervfy_b2.{table}"},
                ).scalar_one()
            )

        self.assertTrue(
            self.connection.exec_driver_sql("""
                SELECT has_function_privilege(
                    'b2_deletion_worker',
                    'vervfy_b2.claim_account_deletion_items(integer,integer)',
                    'EXECUTE'
                )
            """).scalar_one()
        )
        self.assertFalse(
            self.connection.exec_driver_sql("""
                SELECT has_function_privilege(
                    'app_runtime',
                    'vervfy_b2.claim_account_deletion_items(integer,integer)',
                    'EXECUTE'
                )
            """).scalar_one()
        )
        # The worker can reach the narrow procedure, but the default-closed
        # gate prevents it from claiming any object.
        with self.assertRaises(sa.exc.DBAPIError), self.connection.begin_nested():
            self.connection.exec_driver_sql("SET LOCAL ROLE b2_deletion_worker")
            self.connection.exec_driver_sql(
                "SELECT * FROM vervfy_b2.claim_account_deletion_items(1,120)"
            )
