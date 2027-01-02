"""Disposable PostgreSQL coverage for the B2 account-deletion outbox."""

from __future__ import annotations

import ast
import os
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]
CHAIN_HEAD = "0057_b2_account_deletion_outbox"

import sys
sys.path.insert(0, str(ROOT / "tests"))
import test_staging_migrations as fixtures


class B2AccountDeletionOutboxPostgresTests(unittest.TestCase):
    """Run 0057 as its intended login against an isolated PostgreSQL cluster."""

    migration_target = "0056_managed_storage_cleanup_gate"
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
            # 0046's RLS policy is created for the migration login that
            # applied that revision (migration_owner in this shared fixture).
            # Production uses vervfy_prod_migrator, so give the disposable
            # B2 migration login its own narrowly scoped version-table policy.
            connection.exec_driver_sql("""
                CREATE POLICY alembic_version_b2_migration_access
                ON public.alembic_version
                FOR ALL TO vervfy_prod_migrator
                USING (true) WITH CHECK (true)
            """)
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
        # The shared staging fixture must leave this same disposable database
        # at 0056 before the restricted B2 migrator is allowed to continue.
        # Assert the handoff using both the bootstrap and migrator connections;
        # otherwise Alembic can silently treat the database as an empty chain
        # and attempt 0001 with a role that correctly lacks public CREATE.
        with cls.engine.connect() as connection:
            bootstrap_identity = connection.execute(sa.text("""
                SELECT current_database(), current_user,
                       (SELECT version_num FROM public.alembic_version)
            """)).one()
        if bootstrap_identity[2] != "0056_managed_storage_cleanup_gate":
            raise RuntimeError(
                "B2 disposable fixture handoff expected revision "
                "0056_managed_storage_cleanup_gate; got "
                f"{bootstrap_identity[2]!r} in database {bootstrap_identity[0]!r}"
            )

        migration_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        cls.migrator_engine = sa.create_engine(migration_url)
        cls.addClassCleanup(cls.migrator_engine.dispose)
        with cls.migrator_engine.connect() as connection:
            migrator_identity = connection.execute(sa.text("""
                SELECT current_database(), session_user, current_user,
                       (SELECT version_num FROM public.alembic_version)
            """)).one()
        if tuple(migrator_identity) != (
            bootstrap_identity[0],
            "vervfy_prod_migrator",
            "vervfy_prod_migrator",
            "0056_managed_storage_cleanup_gate",
        ):
            raise RuntimeError(
                "B2 migration connection does not see the same 0056 fixture "
                f"database/revision: {tuple(migrator_identity)!r}"
            )

        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": migration_url,
                "MIGRATION_DATABASE_URL": migration_url,
                            },
        ):
            command.upgrade(Config(str(ROOT / "alembic.ini")), CHAIN_HEAD)

        # Seed the disposable storage namespace used by object-insert tests.
        # Keep physical cleanup disabled; this fixture exercises metadata only.
        with cls.engine.begin() as connection:
            # This is disposable fixture bootstrap data, not an application
            # write. Seed it with the fixture's privileged connection; the
            # lifecycle owner intentionally has no INSERT privilege on this
            # control table.
            connection.exec_driver_sql("""
                INSERT INTO vervfy_storage.namespaces(
                    id,namespace_id,environment,endpoint,bucket,
                    physical_cleanup_enabled
                ) VALUES (
                    1,'00000000-0000-4000-8000-000000000051',
                    'disposable-test','https://vervfy.invalid','synthetic',false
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
        # Some concurrency tests commit a real account deletion. Recreate the
        # synthetic account through the privileged disposable fixture
        # connection before each test so test order cannot leak account state.
        with self.engine.begin() as bootstrap:
            bootstrap.execute(
                sa.text("""
                    INSERT INTO public.users(
                        id,username,username_key,password_hash,created_at
                    )
                    VALUES (
                        'a','synthetic-a','synthetic-a',:password_hash,1
                    )
                    ON CONFLICT(id) DO NOTHING
                """),
                {"password_hash": self.passwords["a"][1]},
            )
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

    def _insert_object(self, object_id, *, state="ready", version="b2-version-1"):
        self.connection.execute(
            sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES (
                    :id,'a',1024,:digest,:state,:version,'audio/mpeg'
                )
            """),
            {
                "id": object_id,
                "digest": "a" * 64,
                "state": state,
                "version": version if state == "ready" else None,
            },
        )

    def _insert_storage_object(self, object_id, *, state="ready"):
        self.connection.execute(
            sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reservation_token,upload_verified,reserved_bytes
                ) VALUES (
                    :id,1,'a',:path,'audio','managed',:state,:token,:verified,1024
                )
            """),
            {
                "id": object_id,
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
        object_id = uuid.uuid4()
        self._insert_storage_object(object_id, state="ready")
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
                                "SELECT set_config('app.current_user_id','a',true)"
                            )
                        )
                        # Capture the backend before the account-scoped
                        # advisory lock acquisition: queue_account_storage_cleanup
                        # is the statement expected to block behind the open insert.
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                        started.set()
                        connection.execute(
                            sa.text(
                                "SELECT vervfy_storage.queue_account_storage_cleanup('a')"
                            )
                        )
                        connection.execute(
                            sa.text(
                                "SELECT vervfy_storage.delete_account_recording_claims('a')"
                            )
                        )
                        connection.exec_driver_sql(
                            "DELETE FROM public.users WHERE id='a'"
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
            "account deletion did not wait for the in-flight Supabase object insert",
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
        self._delete_account("a")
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
                                    :id,1,'a',:path,'audio','managed',
                                    'reserved',:token
                                )
                            """),
                            {
                                "id": uuid.uuid4(),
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

    def test_user_store_delete_preserves_both_provider_cleanup_obligations(self):
        import auth

        storage_object_id = uuid.uuid4()
        b2_object_id = uuid.uuid4()
        self._insert_storage_object(storage_object_id)
        self._insert_object(b2_object_id)
        self.transaction.commit()

        sessions = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )

        @event.listens_for(sessions, "after_begin")
        def set_application_tenant(session, _transaction, connection):
            connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
            connection.execute(
                sa.text(
                    "SELECT pg_catalog.set_config("
                    "'app.current_user_id', :owner, true)"
                ),
                {"owner": session.info["tenant_id"]},
            )

        with patch.object(
            auth,
            "tenant_session",
            side_effect=lambda owner: sessions(info={"tenant_id": owner}),
        ):
            auth.UserStore().delete_user("a")

        with self.engine.connect() as connection:
            supabase_state = connection.execute(
                sa.text("""
                    SELECT state FROM vervfy_storage.cleanup_jobs
                    WHERE object_id=:object_id
                """),
                {"object_id": storage_object_id},
            ).scalar_one()
            b2_item = connection.execute(
                sa.text("""
                    SELECT i.status,i.provider_version_id
                    FROM vervfy_b2.account_deletion_requests r
                    JOIN vervfy_b2.account_deletion_items i
                      ON i.request_id=r.id
                    WHERE r.owner='a' AND i.object_id=:object_id
                """),
                {"object_id": b2_object_id},
            ).one()
            supabase_gate_enabled = connection.execute(
                sa.text("""
                    SELECT enabled FROM vervfy_storage.cleanup_gate
                    WHERE singleton
                """)
            ).scalar_one()
            b2_gate_enabled = connection.execute(
                sa.text("""
                    SELECT enabled FROM vervfy_b2.account_deletion_gate
                    WHERE singleton
                """)
            ).scalar_one()

        self.assertEqual(supabase_state, "pending")
        self.assertEqual(
            (b2_item.status, b2_item.provider_version_id), ("pending", "b2-version-1")
        )
        self.assertFalse(supabase_gate_enabled)
        self.assertFalse(b2_gate_enabled)

    def test_account_deletion_removes_tenant_recording_claim_metadata(self):
        self.connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
        self.connection.execute(
            sa.text("SELECT set_config('app.current_user_id','a',true)")
        )
        self.connection.execute(
            sa.text("""
                SELECT * FROM vervfy_storage.begin_recording_upload(
                    :content,:title,:artist,123.0,
                    'supabase',1024,:sha256,'audio/mpeg','mp3',1000000000
                )
            """),
            {
                "content": "c" * 64,
                "title": "Private test title A",
                "artist": "Private test artist A",
                "sha256": "c" * 64,
            },
        )
        self.connection.execute(
            sa.text("""
                SELECT set_config('app.current_user_id','b',true)
            """)
        )
        self.connection.execute(
            sa.text("""
                SELECT * FROM vervfy_storage.begin_recording_upload(
                    :content,:title,:artist,123.0,
                    'supabase',1024,:sha256,'audio/mpeg','mp3',1000000000
                )
            """),
            {
                "content": "d" * 64,
                "title": "Private test title B",
                "artist": "Private test artist B",
                "sha256": "d" * 64,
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
        object_id = uuid.uuid4()
        self._insert_object(object_id)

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
                                "SELECT set_config('app.current_user_id','a',true)"
                            )
                        )
                        connection.execute(
                            sa.text(
                                "SELECT vervfy_storage.delete_account_recording_claims('a')"
                            )
                        )
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                        started.set()
                        connection.exec_driver_sql(
                            "DELETE FROM public.users WHERE id='a'"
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
                    WHERE r.owner='a'
                """)
            ).one()
            self.assertEqual(item.object_id, object_id)
            self.assertEqual(item.status, "pending")
            self.assertFalse(
                connection.exec_driver_sql(
                    "SELECT EXISTS(SELECT 1 FROM public.users WHERE id='a')"
                ).scalar_one()
            )

    def test_upload_waiting_behind_delete_is_rejected(self):
        self._delete_account("a")
        object_id = uuid.uuid4()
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
                                    :id,'a',512,:digest,'held',NULL,'audio/mpeg'
                                )
                            """),
                            {"id": object_id, "digest": "e" * 64},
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
                            WHERE id=:object_id
                        )
                    """),
                    {"object_id": object_id},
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
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            gate_enabled = connection.exec_driver_sql(
                "SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton"
            ).scalar_one()
            connection.exec_driver_sql("RESET ROLE")
            self.assertTrue(gate_enabled)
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



class B2DeletionItemScopedClaimsPostgresTests(unittest.TestCase):
    """Exercise 0060 against a disposable 0059-shaped PostgreSQL database."""

    migration_target = "0056_managed_storage_cleanup_gate"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        # Reuse the isolated 0057 role/schema fixture, but do not inherit its
        # tests. 0059's production-only inventory preflight is intentionally
        # not run against synthetic data; its schema/function security shape
        # is supplied by the preceding migration and then the revision marker
        # is advanced solely inside this disposable database.
        B2AccountDeletionOutboxPostgresTests.setUpClass.__func__(cls)
        # Install the exact 0059 claim-function DDL in this disposable
        # database without invoking 0059's production-only inventory preflight.
        # This makes the fixture reject synthetic owners before 0060, rather
        # than merely relabeling the unrestricted 0057 function as revision 0059.
        migration_source = (
            ROOT / "alembic/versions/0059_b2_deletion_claim_scope.py"
        ).read_text()
        migration_tree = ast.parse(migration_source)
        claim_ddl = None
        for node in ast.walk(migration_tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            argument = node.args[0]
            if (
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, str)
                and "CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items"
                in argument.value
            ):
                claim_ddl = argument.value
                break
        if claim_ddl is None:
            raise AssertionError("Could not extract the exact 0059 claim-function DDL")

        with cls.engine.begin() as connection:
            # 0057 deliberately revokes the owner's schema CREATE privilege.
            # Recreate it only for this exact DDL installation, then revoke it.
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_b2 TO vervfy_b2_deletion_owner"
            )
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            connection.exec_driver_sql(claim_ddl)
            connection.exec_driver_sql("RESET ROLE")
            connection.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA vervfy_b2 FROM vervfy_b2_deletion_owner"
            )
            definition = connection.exec_driver_sql("""
                SELECT pg_catalog.pg_get_functiondef(
                    'vervfy_b2.claim_account_deletion_items(integer,integer)'::regprocedure
                )
            """).scalar_one()
            if "9db0e131461940ec9d3fc22654e13346" not in definition:
                raise AssertionError("0059 owner restriction was not installed")
            connection.exec_driver_sql(
                "UPDATE public.alembic_version "
                "SET version_num='0059_b2_deletion_claim_scope'"
            )
        migration_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": migration_url,
                "MIGRATION_DATABASE_URL": migration_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0060_b2_deletion_item_scoped_claims",
            )
        cls.worker_engine = sa.create_engine(
            cls.url.set(username="b2_deletion_worker")
        )
        cls.addClassCleanup(cls.worker_engine.dispose)

    def test_0060_claims_eligible_item_beside_held_item_and_refreshes_exhausted(self):
        mixed_request = uuid.uuid4()
        mixed_pending = uuid.uuid4()
        mixed_held = uuid.uuid4()
        mixed_expired = uuid.uuid4()
        exhausted_request = uuid.uuid4()
        exhausted_item = uuid.uuid4()

        with self.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
            connection.execute(
                sa.text("""
                    INSERT INTO vervfy_b2.account_deletion_requests(id,owner,status)
                    VALUES
                      (:mixed_request,'synthetic-mixed-owner','held'),
                      (:exhausted_request,'synthetic-exhausted-owner','pending')
                """),
                {
                    "mixed_request": mixed_request,
                    "exhausted_request": exhausted_request,
                },
            )
            connection.execute(
                sa.text("""
                    INSERT INTO vervfy_b2.account_deletion_items(
                        request_id,object_id,object_key,provider_version_id,
                        size,digest,content_type,source_state,status,
                        attempt_count,next_attempt_at,failure_code,
                        lease_token,lease_expires_at
                    ) VALUES
                      (:mixed_request,:pending_id,:pending_key,'version-pending',
                       1024,:digest,'audio/mpeg','ready','pending',0,
                       pg_catalog.clock_timestamp()-interval '1 second',NULL,NULL,NULL),
                      (:mixed_request,:held_id,:held_key,'version-held',
                       1024,:digest,'audio/mpeg','ready','held',3,
                       pg_catalog.clock_timestamp(),'manual_review',NULL,NULL),
                      (:mixed_request,:expired_id,:expired_key,'version-expired',
                       1024,:digest,'audio/mpeg','ready','leased',2,
                       pg_catalog.clock_timestamp()-interval '2 minutes','lease_expired',
                       :expired_token,
                       pg_catalog.clock_timestamp()-interval '1 minute'),
                      (:exhausted_request,:exhausted_id,:exhausted_key,'version-exhausted',
                       1024,:digest,'audio/mpeg','ready','retry',100,
                       pg_catalog.clock_timestamp()-interval '1 second',NULL,NULL,NULL)
                """),
                {
                    "mixed_request": mixed_request,
                    "pending_id": mixed_pending,
                    "pending_key": f"media/{mixed_pending}",
                    "held_id": mixed_held,
                    "held_key": f"media/{mixed_held}",
                    "expired_id": mixed_expired,
                    "expired_key": f"media/{mixed_expired}",
                    "expired_token": uuid.uuid4(),
                    "exhausted_request": exhausted_request,
                    "exhausted_id": exhausted_item,
                    "exhausted_key": f"media/{exhausted_item}",
                    "digest": "a" * 64,
                },
            )

        with self.migrator_engine.begin() as connection:
            connection.exec_driver_sql(
                "SELECT vervfy_b2.set_account_deletion_enabled(true)"
            )
        try:
            with self.worker_engine.begin() as connection:
                claimed = connection.execute(
                    sa.text("""
                        SELECT request_id,object_id,attempt_count
                        FROM vervfy_b2.claim_account_deletion_items(10,120)
                    """)
                ).all()
            self.assertEqual(
                {
                    (row.request_id, row.object_id, row.attempt_count)
                    for row in claimed
                },
                {
                    (mixed_request, mixed_pending, 1),
                    (mixed_request, mixed_expired, 3),
                },
            )

            with self.engine.connect() as connection:
                states = connection.execute(
                    sa.text("""
                        SELECT request_id,object_id,status,attempt_count,failure_code
                        FROM vervfy_b2.account_deletion_items
                        ORDER BY request_id,object_id
                    """)
                ).all()
                by_id = {row.object_id: row for row in states}
                self.assertEqual(by_id[mixed_pending].status, "leased")
                self.assertEqual(by_id[mixed_held].status, "held")
                self.assertEqual(by_id[mixed_expired].status, "leased")
                self.assertEqual(by_id[mixed_expired].attempt_count, 3)
                self.assertEqual(by_id[mixed_expired].failure_code, "lease_expired")
                self.assertEqual(by_id[exhausted_item].status, "held")
                self.assertEqual(by_id[exhausted_item].attempt_count, 100)
                parents = dict(connection.execute(
                    sa.text("""
                        SELECT id,status FROM vervfy_b2.account_deletion_requests
                        WHERE id IN (:mixed_request,:exhausted_request)
                    """),
                    {
                        "mixed_request": mixed_request,
                        "exhausted_request": exhausted_request,
                    },
                ).all())
                self.assertEqual(parents[mixed_request], "processing")
                self.assertEqual(parents[exhausted_request], "held")
        finally:
            with self.migrator_engine.begin() as connection:
                connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(false)"
                )
