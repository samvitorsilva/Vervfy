"""Disposable PostgreSQL coverage for global claims and maintainer protection."""

from __future__ import annotations

import os
from runpy import run_path
import sys
import threading
import time
import uuid
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = run_path(
    str(ROOT / "alembic/versions/0062_b2_deletion_all_accounts.py")
)
PROTECTED_OWNER = MIGRATION["PROTECTED_OWNER"]
HELD_OWNER = MIGRATION["HELD_OWNER"]
sys.path.insert(0, str(ROOT / "tests"))
import test_b2_account_deletion_outbox as outbox_tests


class B2DeletionAllAccountsMigrationTests(unittest.TestCase):
    migration_target = "0056_managed_storage_cleanup_gate"
    account_snapshot = staticmethod(
        outbox_tests.B2AccountDeletionOutboxPostgresTests.account_snapshot
    )

    @classmethod
    def setUpClass(cls):
        # Reuse the disposable 0057 role fixture and its 0060-shaped
        # production migration login, then apply the remaining forward fixes.
        outbox_tests.B2DeletionItemScopedClaimsPostgresTests.setUpClass.__func__(cls)
        migration_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        protected_request, protected_item = uuid.uuid4(), uuid.uuid4()
        owner_a_request = uuid.uuid4()
        owner_a_items = [uuid.uuid4() for _ in range(81)]
        with cls.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_requests(id,owner,status)
                VALUES
                  (:request_id,:owner,'processing'),
                  (:owner_a_request,:owner_a,'held')
            """), {
                "request_id": protected_request,
                "owner": PROTECTED_OWNER,
                "owner_a_request": owner_a_request,
                "owner_a": HELD_OWNER,
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_items(
                    request_id,object_id,object_key,provider_version_id,size,
                    digest,content_type,source_state,status,lease_token,
                    lease_expires_at
                ) VALUES (
                    :request_id,:object_id,:object_key,'synthetic-version',
                    1024,:digest,'audio/mpeg','ready','leased',:lease_token,
                    :lease_expires_at
                )
            """), {
                "request_id": protected_request,
                "object_id": protected_item,
                "object_key": f"media/{protected_item}",
                "digest": "a" * 64,
                "lease_token": uuid.uuid4(),
                "lease_expires_at": datetime.now(UTC) + timedelta(minutes=10),
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_items(
                    request_id,object_id,object_key,provider_version_id,size,
                    digest,content_type,source_state,status,failure_code,
                    verified_absent_at
                ) VALUES (
                    :request_id,:object_id,:object_key,:version_id,1024,
                    :digest,'audio/mpeg','ready',:status,:failure_code,
                    :verified_absent_at
                )
            """), [
                {
                    "request_id": owner_a_request,
                    "object_id": object_id,
                    "object_key": f"media/{object_id}",
                    "version_id": f"owner-a-version-{index}",
                    "digest": "a" * 64,
                    "status": "done" if index < 59 else "held",
                    "failure_code": None if index < 59 else "manual_review",
                    "verified_absent_at": (
                        datetime.now(UTC) if index < 59 else None
                    ),
                }
                for index, object_id in enumerate(owner_a_items)
            ])
        cls.owner_a_request = owner_a_request
        cls.owner_a_items = owner_a_items
        migration_env = {
            "DATABASE_URL": migration_url,
            "MIGRATION_DATABASE_URL": migration_url,
        }
        with patch.dict(
            os.environ,
            migration_env,
        ):
            try:
                command.upgrade(
                    Config(str(ROOT / "alembic.ini")),
                    "0062_b2_deletion_all_accounts",
                )
            except RuntimeError as exc:
                if "maintainer or Owner A B2 leases remain" not in str(exc):
                    raise
                cls.protected_owner_lease_preflight_verified = True
            else:
                raise AssertionError(
                    "0062 must refuse to proceed with a protected-owner lease"
                )
        with cls.engine.connect() as connection:
            revision = connection.execute(sa.text(
                "SELECT version_num FROM public.alembic_version"
            )).scalar_one()
            gate = connection.execute(sa.text("""
                SELECT enabled FROM vervfy_b2.account_deletion_gate
                WHERE singleton
            """)).scalar_one()
        if revision != "0060_b2_deletion_item_scoped_claims" or gate is not False:
            raise AssertionError(
                "Rejected 0062 attempt must preserve revision and closed gate; "
                f"got revision={revision!r}, gate={gate!r}"
            )
        with cls.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
            connection.execute(sa.text("""
                DELETE FROM vervfy_b2.account_deletion_items
                WHERE request_id=:request_id
            """), {"request_id": protected_request})
            connection.execute(sa.text("""
                DELETE FROM vervfy_b2.account_deletion_requests
                WHERE id=:request_id
            """), {"request_id": protected_request})

        with cls.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
            connection.execute(sa.text("""
                UPDATE vervfy_b2.account_deletion_items
                   SET status='pending',failure_code=NULL
                 WHERE request_id=:request_id AND object_id=:object_id
            """), {
                "request_id": owner_a_request,
                "object_id": owner_a_items[59],
            })
        with patch.dict(os.environ, migration_env):
            try:
                command.upgrade(
                    Config(str(ROOT / "alembic.ini")),
                    "0062_b2_deletion_all_accounts",
                )
            except RuntimeError as exc:
                if "reviewed 59 verified-done and 22 held items" not in str(exc):
                    raise
                cls.owner_a_inventory_preflight_verified = True
            else:
                raise AssertionError(
                    "0062 must reject a changed Owner A inventory baseline"
                )
        with cls.engine.connect() as connection:
            revision = connection.execute(sa.text(
                "SELECT version_num FROM public.alembic_version"
            )).scalar_one()
            gate = connection.execute(sa.text("""
                SELECT enabled FROM vervfy_b2.account_deletion_gate
                WHERE singleton
            """)).scalar_one()
        if revision != "0060_b2_deletion_item_scoped_claims" or gate is not False:
            raise AssertionError(
                "Rejected Owner A inventory must preserve revision and closed gate; "
                f"got revision={revision!r}, gate={gate!r}"
            )
        with cls.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
            connection.execute(sa.text("""
                UPDATE vervfy_b2.account_deletion_items
                   SET status='held',failure_code='manual_review'
                 WHERE request_id=:request_id AND object_id=:object_id
            """), {
                "request_id": owner_a_request,
                "object_id": owner_a_items[59],
            })
        with patch.dict(os.environ, migration_env):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0062_b2_deletion_all_accounts",
            )
        # 0063 requires the temporary lifecycle-owner CREATE privilege.
        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_storage "
                "TO vervfy_storage_lifecycle_owner"
            )
        with patch.dict(os.environ, migration_env):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0063_upload_finalization_deletion_lock",
            )
        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_storage "
                "TO vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_b2 "
                "TO vervfy_b2_deletion_owner"
            )
            connection.exec_driver_sql("""
                GRANT migration_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
        with patch.dict(os.environ, migration_env):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0065_protect_maintainer_storage_queue",
            )
        # 0066 needs temporary CREATE on both owner schemas and SET ROLE to
        # the existing cleanup_jobs owner; all temporary grants are removed
        # immediately after this disposable migration.
        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_storage "
                "TO vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_b2 "
                "TO vervfy_b2_deletion_owner"
            )
        from scripts import production_migration as production_runner

        runner_engine = sa.create_engine(migration_url)
        cls.addClassCleanup(runner_engine.dispose)
        with runner_engine.connect() as connection:
            production_runner._check_account_deletion_followup_preflight(
                connection,
                production_runner.ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
            )
        with patch.dict(os.environ, migration_env):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0066_terminal_cleanup_recovery",
            )
        with runner_engine.connect() as connection:
            production_runner._verify_b2_deletion_claims_postflight(
                connection,
                production_runner.ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
            )
            production_runner._verify_account_deletion_followup_postflight(
                connection,
                production_runner.ACCOUNT_DELETION_RECOVERY_TARGET_REVISION,
            )

        cls.unrecorded_storage_object = uuid.uuid4()
        cls.unrecorded_storage_owner = uuid.uuid4().hex
        cls.unrecorded_b2_request = uuid.uuid4()
        cls.unrecorded_b2_item = uuid.uuid4()
        cls.unrecorded_b2_owner = uuid.uuid4().hex
        with cls.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES (
                    :owner,:username,:username,
                    'synthetic-password-hash',1
                )
            """), {
                "owner": cls.unrecorded_storage_owner,
                "username": f"audit-{cls.unrecorded_storage_owner[:12]}",
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reservation_token,upload_verified,reserved_bytes
                ) VALUES (
                    :id,1,:owner,:path,'audio','managed','hold',
                    :token,false,1024
                )
            """), {
                "id": cls.unrecorded_storage_object,
                "owner": cls.unrecorded_storage_owner,
                "path": f"test/unrecorded-{cls.unrecorded_storage_object}.mp3",
                "token": uuid.uuid4(),
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.cleanup_jobs(
                    object_id,requested_by,state
                ) VALUES (:id,:owner,'held')
            """), {
                "id": cls.unrecorded_storage_object,
                "owner": cls.unrecorded_storage_owner,
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_requests(id,owner,status)
                VALUES (:request,:owner,'held')
            """), {
                "request": cls.unrecorded_b2_request,
                "owner": cls.unrecorded_b2_owner,
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_items(
                    request_id,object_id,object_key,provider_version_id,size,
                    digest,content_type,source_state,status
                ) VALUES (
                    :request,:object,:object_key,
                    NULL,1024,:digest,'audio/mpeg',
                    'held','held'
                )
            """), {
                "request": cls.unrecorded_b2_request,
                "object": cls.unrecorded_b2_item,
                "object_key": f"media/{cls.unrecorded_b2_item}",
                "digest": "a" * 64,
            })

        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_storage "
                "TO vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "GRANT CREATE ON SCHEMA vervfy_b2 "
                "TO vervfy_b2_deletion_owner"
            )
        with runner_engine.connect() as connection:
            production_runner._check_account_deletion_followup_preflight(
                connection,
                production_runner.ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
            )
        with patch.dict(os.environ, migration_env):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0067_auditable_account_cleanup_holds",
            )
        with runner_engine.connect() as connection:
            production_runner._verify_b2_deletion_claims_postflight(
                connection,
                production_runner.ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
            )
            production_runner._verify_account_deletion_followup_postflight(
                connection,
                production_runner.ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
            )
        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA vervfy_storage "
                "FROM vervfy_storage_lifecycle_owner"
            )
            connection.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA vervfy_b2 "
                "FROM vervfy_b2_deletion_owner"
            )
            connection.exec_driver_sql(
                "REVOKE migration_owner FROM vervfy_prod_migrator"
            )
        cls.runtime_engine = sa.create_engine(cls.url.set(username="app_runtime"))
        cls.addClassCleanup(cls.runtime_engine.dispose)
        cls.storage_worker_engine = sa.create_engine(
            cls.url.set(username="storage_cleanup_worker")
        )
        cls.addClassCleanup(cls.storage_worker_engine.dispose)
        cls.b2_worker_engine = sa.create_engine(
            cls.url.set(username="b2_deletion_worker")
        )
        cls.addClassCleanup(cls.b2_worker_engine.dispose)

    def _set_b2_upload_policy(self, enabled):
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.execute(sa.text(
                "UPDATE vervfy_b2.policy SET enabled=:enabled WHERE id=1"
            ), {"enabled": enabled})
            connection.exec_driver_sql("RESET ROLE")

    def _new_actor(self):
        actor = uuid.uuid4().hex
        username = f"race-{actor[:12]}"
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES (:id,:username,:username,'synthetic-password-hash',1)
            """), {"id": actor, "username": username})
        return actor

    def _reserve_upload(self, provider, actor):
        if provider == "b2":
            object_id = uuid.uuid4()
            self._set_b2_upload_policy(True)
            try:
                with self.runtime_engine.begin() as connection:
                    connection.execute(
                        sa.text(
                            "SELECT set_config('app.current_user_id',:actor,true)"
                        ),
                        {"actor": actor},
                    )
                    connection.execute(sa.text("""
                        SELECT vervfy_b2.reserve_object(
                            :id,1024,:digest,'audio/mpeg'
                        )
                    """), {"id": object_id, "digest": "b" * 64})
            finally:
                self._set_b2_upload_policy(False)
            return {
                "object_id": object_id,
                "token": None,
                "path": f"media/{object_id}",
                "version": f"synthetic-version-{uuid.uuid4()}",
            }

        with self.runtime_engine.begin() as connection:
            connection.execute(
                sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                {"actor": actor},
            )
            allocation = connection.execute(sa.text("""
                SELECT * FROM vervfy_storage.reserve_sized_upload_object(
                    'audio','mp3',15,:digest,157286400
                )
            """), {"digest": "a" * 64}).one()
            connection.execute(sa.text("""
                SELECT vervfy_storage.advance_upload(:object_id,:token,'uploading')
            """), {
                "object_id": allocation.object_id,
                "token": allocation.upload_token,
            })
            return {
                "object_id": allocation.object_id,
                "token": allocation.upload_token,
                "path": allocation.object_path,
                "version": None,
            }

    def _delete_actor(
        self, actor, *, started=None, hold=None, release=None, outcome=None
    ):
        try:
            with self.runtime_engine.connect() as connection:
                with connection.begin():
                    connection.execute(
                        sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                        {"actor": actor},
                    )
                    if outcome is not None:
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                    if started is not None:
                        started.set()
                    connection.execute(sa.text("""
                        SELECT vervfy_storage.queue_account_storage_cleanup(:actor)
                    """), {"actor": actor})
                    connection.execute(sa.text("""
                        SELECT vervfy_storage.delete_account_recording_claims(:actor)
                    """), {"actor": actor})
                    connection.execute(
                        sa.text("DELETE FROM public.users WHERE id=:actor"),
                        {"actor": actor},
                    )
                    if hold is not None:
                        hold.set()
                        if not release.wait(timeout=10):
                            raise TimeoutError("test did not release account deletion")
            if outcome is not None:
                outcome["done"] = True
        except Exception as exc:
            if outcome is not None:
                outcome["error"] = exc

    def _finalize_after_upload(
        self, provider, actor, upload, *, started=None, hold_lock=False,
        hold=None, release=None, outcome=None
    ):
        try:
            if provider == "b2":
                self._set_b2_upload_policy(True)
            with self.runtime_engine.connect() as connection:
                with connection.begin():
                    connection.execute(
                        sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                        {"actor": actor},
                    )
                    if outcome is not None:
                        outcome["pid"] = connection.exec_driver_sql(
                            "SELECT pg_backend_pid()"
                        ).scalar_one()
                    if started is not None:
                        started.set()
                    if hold_lock:
                        connection.execute(sa.text("""
                            SELECT pg_catalog.pg_advisory_xact_lock(
                                pg_catalog.hashtextextended(:actor,94855734117977)
                            )
                        """), {"actor": actor})
                        hold.set()
                        if not release.wait(timeout=10):
                            raise TimeoutError("test did not release finalization")
                    if provider == "supabase":
                        connection.execute(sa.text("""
                            SELECT vervfy_storage.advance_upload(
                                :object_id,:token,'ready'
                            )
                        """), {
                            "object_id": upload["object_id"],
                            "token": upload["token"],
                        })
                    else:
                        connection.execute(sa.text("""
                            SELECT vervfy_b2.mark_object_ready(:object_id,:version)
                        """), {
                            "object_id": upload["object_id"],
                            "version": upload["version"],
                        })
            if outcome is not None:
                outcome["done"] = True
        except Exception as exc:
            if outcome is not None:
                outcome["error"] = exc
        finally:
            if provider == "b2":
                self._set_b2_upload_policy(False)

    def _wait_for_lock_wait(self, pid, finished, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not finished.is_set():
            with self.engine.connect() as connection:
                waiting = connection.execute(sa.text("""
                    SELECT wait_event_type='Lock'
                    FROM pg_catalog.pg_stat_activity WHERE pid=:pid
                """), {"pid": pid}).scalar_one_or_none()
            if waiting:
                return True
            time.sleep(0.01)
        return False

    def _assert_cleanup_obligation(self, provider, actor, upload):
        with self.engine.connect() as connection:
            gates = connection.execute(sa.text("""
                SELECT
                  (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton),
                  (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton)
            """)).one()
            self.assertEqual(tuple(gates), (False, False))
            self.assertFalse(connection.execute(sa.text("""
                SELECT EXISTS(SELECT 1 FROM public.users WHERE id=:actor)
            """), {"actor": actor}).scalar_one())
            if provider == "supabase":
                record = connection.execute(sa.text("""
                    SELECT o.state,o.upload_verified,o.path,j.state,
                           j.requested_by,j.object_id
                    FROM vervfy_storage.objects o
                    JOIN vervfy_storage.cleanup_jobs j ON j.object_id=o.id
                    WHERE o.id=:object_id
                """), {"object_id": upload["object_id"]}).one_or_none()
                self.assertIsNotNone(record)
                self.assertEqual(tuple(record), (
                    "ready", True, upload["path"], "pending", actor,
                    upload["object_id"],
                ))
                self.assertEqual(
                    connection.execute(sa.text("""
                        SELECT count(*) FROM vervfy_storage.cleanup_jobs
                        WHERE object_id=:object_id
                    """), {"object_id": upload["object_id"]}).scalar_one(),
                    1,
                )
                return

            record = connection.execute(sa.text("""
                SELECT o.state,o.version,r.owner,r.status,i.object_id,
                       i.object_key,i.source_state,i.status,i.provider_version_id
                FROM vervfy_b2.objects o
                JOIN vervfy_b2.account_deletion_requests r ON r.owner=o.owner
                JOIN vervfy_b2.account_deletion_items i
                  ON i.request_id=r.id AND i.object_id=o.id
                WHERE o.id=:object_id
            """), {"object_id": upload["object_id"]}).one_or_none()
            self.assertIsNotNone(record)
            self.assertEqual(tuple(record), (
                "ready", upload["version"], actor, "pending",
                upload["object_id"], upload["path"], "ready", "pending",
                upload["version"],
            ))
            self.assertEqual(
                connection.execute(sa.text("""
                    SELECT count(*) FROM vervfy_b2.account_deletion_items i
                    JOIN vervfy_b2.account_deletion_requests r
                      ON r.id=i.request_id
                    WHERE r.owner=:actor AND i.object_id=:object_id
                """), {
                    "actor": actor,
                    "object_id": upload["object_id"],
                }).scalar_one(),
                1,
            )

    def _run_finalization_first(self, provider):
        actor = self._new_actor()
        upload = self._reserve_upload(provider, actor)
        # The synthetic provider PUT has succeeded; pause before DB finalization.
        provider_upload_succeeded = threading.Event()
        provider_upload_succeeded.set()
        finalizer_holds_lock = threading.Event()
        allow_finalization = threading.Event()
        finalizer_finished = threading.Event()
        delete_started = threading.Event()
        delete_finished = threading.Event()
        finalizer_outcome = {}
        delete_outcome = {}

        def finalize():
            self._finalize_after_upload(
                provider, actor, upload, hold_lock=True,
                hold=finalizer_holds_lock, release=allow_finalization,
                outcome=finalizer_outcome,
            )
            finalizer_finished.set()

        def delete():
            self._delete_actor(
                actor, started=delete_started, outcome=delete_outcome
            )
            delete_finished.set()

        finalizer_thread = threading.Thread(target=finalize, daemon=True)
        delete_thread = None
        finalizer_thread.start()
        try:
            self.assertTrue(finalizer_holds_lock.wait(timeout=5))
            self.assertTrue(provider_upload_succeeded.is_set())
            delete_thread = threading.Thread(target=delete, daemon=True)
            delete_thread.start()
            self.assertTrue(delete_started.wait(timeout=5))
            self.assertTrue(
                self._wait_for_lock_wait(delete_outcome["pid"], delete_finished),
                "account deletion did not block behind upload finalization",
            )
            allow_finalization.set()
            self.assertTrue(finalizer_finished.wait(timeout=10))
            self.assertTrue(delete_finished.wait(timeout=10))
            finalizer_thread.join(timeout=5)
            delete_thread.join(timeout=5)
            self.assertNotIn("error", finalizer_outcome, repr(finalizer_outcome.get("error")))
            self.assertNotIn("error", delete_outcome, repr(delete_outcome.get("error")))
        finally:
            allow_finalization.set()
            finalizer_thread.join(timeout=10)
            if delete_thread is not None:
                delete_thread.join(timeout=10)
        self._assert_cleanup_obligation(provider, actor, upload)

    def _run_deletion_first(self, provider):
        actor = self._new_actor()
        upload = self._reserve_upload(provider, actor)
        # The synthetic provider PUT has succeeded; pause before DB finalization.
        provider_upload_succeeded = threading.Event()
        provider_upload_succeeded.set()
        deletion_holds_lock = threading.Event()
        allow_deletion_commit = threading.Event()
        delete_started = threading.Event()
        finalizer_started = threading.Event()
        finalizer_finished = threading.Event()
        delete_finished = threading.Event()
        finalizer_outcome = {}
        delete_outcome = {}

        def delete():
            self._delete_actor(
                actor, started=delete_started, hold=deletion_holds_lock,
                release=allow_deletion_commit, outcome=delete_outcome,
            )
            delete_finished.set()

        def finalize():
            self._finalize_after_upload(
                provider, actor, upload, started=finalizer_started,
                outcome=finalizer_outcome,
            )
            finalizer_finished.set()

        delete_thread = threading.Thread(target=delete, daemon=True)
        delete_thread.start()
        finalizer_thread = None
        try:
            self.assertTrue(delete_started.wait(timeout=5))
            self.assertTrue(deletion_holds_lock.wait(timeout=5))
            self.assertTrue(provider_upload_succeeded.is_set())
            finalizer_thread = threading.Thread(target=finalize, daemon=True)
            finalizer_thread.start()
            self.assertTrue(finalizer_started.wait(timeout=5))
            self.assertTrue(
                self._wait_for_lock_wait(
                    finalizer_outcome["pid"], finalizer_finished
                ),
                "upload finalization did not block behind account deletion",
            )
            allow_deletion_commit.set()
            self.assertTrue(delete_finished.wait(timeout=10))
            self.assertTrue(finalizer_finished.wait(timeout=10))
            delete_thread.join(timeout=5)
            finalizer_thread.join(timeout=5)
            self.assertNotIn("error", delete_outcome, repr(delete_outcome.get("error")))
            self.assertNotIn(
                "error", finalizer_outcome, repr(finalizer_outcome.get("error"))
            )
        finally:
            allow_deletion_commit.set()
            if finalizer_thread is not None:
                finalizer_thread.join(timeout=10)
            delete_thread.join(timeout=10)
        self._assert_cleanup_obligation(provider, actor, upload)

    def test_upload_finalization_lock_wins_for_both_providers(self):
        for provider in ("supabase", "b2"):
            with self.subTest(provider=provider):
                self._run_finalization_first(provider)

    def test_z_account_deletion_lock_wins_for_both_providers(self):
        for provider in ("supabase", "b2"):
            with self.subTest(provider=provider):
                self._run_deletion_first(provider)

    def test_migration_fails_closed_for_protected_owner_lease(self):
        self.assertTrue(self.protected_owner_lease_preflight_verified)

    def test_migration_fails_closed_for_changed_owner_a_inventory(self):
        self.assertTrue(self.owner_a_inventory_preflight_verified)

    def test_owner_a_verified_history_is_preserved_and_held_items_stay_protected(self):
        with self.engine.connect() as connection:
            states = connection.execute(sa.text("""
                SELECT status,count(*)
                  FROM vervfy_b2.account_deletion_items
                 WHERE request_id=:request_id
                 GROUP BY status
                 ORDER BY status
            """), {"request_id": self.owner_a_request}).all()
            parent_status = connection.execute(sa.text("""
                SELECT status FROM vervfy_b2.account_deletion_requests
                 WHERE id=:request_id
            """), {"request_id": self.owner_a_request}).scalar_one()
        self.assertEqual(states, [("done", 59), ("held", 22)])
        self.assertEqual(parent_status, "held")

    def test_0067_backfills_unrecorded_holds_without_changing_status(self):
        with self.engine.connect() as connection:
            storage = connection.execute(sa.text("""
                SELECT j.state,j.error_code,o.state
                  FROM vervfy_storage.cleanup_jobs j
                  JOIN vervfy_storage.objects o ON o.id=j.object_id
                 WHERE j.object_id=:object
            """), {"object": self.unrecorded_storage_object}).one()
            b2 = connection.execute(sa.text("""
                SELECT status,failure_code
                  FROM vervfy_b2.account_deletion_items
                 WHERE request_id=:request AND object_id=:object
            """), {
                "request": self.unrecorded_b2_request,
                "object": self.unrecorded_b2_item,
            }).one()
        self.assertEqual(tuple(storage), ("held", "unrecorded_hold_reason", "hold"))
        self.assertEqual(tuple(b2), ("held", "unrecorded_hold_reason"))

    def test_0067_supabase_enqueue_records_each_queue_time_hold_reason(self):
        actor = uuid.uuid4().hex
        reasons = {
            "legacy": ("legacy", "ready", "legacy_object"),
            "reserved": ("managed", "reserved", "object_reserved"),
            "uploading": ("managed", "uploading", "object_uploading"),
            "hold": ("managed", "hold", "object_on_hold"),
        }
        object_ids = {key: uuid.uuid4() for key in reasons}
        transition_id = uuid.uuid4()
        transition_token = uuid.uuid4()
        all_object_ids = list(object_ids.values()) + [transition_id]
        try:
            with self.engine.begin() as connection:
                connection.execute(sa.text("""
                    INSERT INTO public.users(
                        id,username,username_key,password_hash,created_at
                    ) VALUES (
                        :owner,:username,:username,
                        'synthetic-password-hash',1
                    )
                """), {
                    "owner": actor,
                    "username": f"audit-{actor[:12]}",
                })
                for name, (classification, state, _reason) in reasons.items():
                    connection.execute(sa.text("""
                        INSERT INTO vervfy_storage.objects(
                            id,namespace_id,tenant_id,path,kind,classification,
                            state,reservation_token,upload_verified,reserved_bytes
                        ) VALUES (
                            :id,1,:actor,:path,:kind,:classification,:state,
                            :token,false,1024
                        )
                    """), {
                        "id": object_ids[name],
                        "actor": actor,
                        "path": f"audit/{object_ids[name]}.mp3",
                        "kind": "legacy" if name == "legacy" else "audio",
                        "classification": classification,
                        "state": state,
                        "token": None if name == "legacy" else uuid.uuid4(),
                    })
                connection.execute(sa.text("""
                    INSERT INTO vervfy_storage.objects(
                        id,namespace_id,tenant_id,path,kind,classification,state,
                        reservation_token,upload_verified,reserved_bytes
                    ) VALUES (
                        :id,1,:actor,:path,'audio','managed','reserved',
                        :token,false,1024
                    )
                """), {
                    "id": transition_id,
                    "actor": actor,
                    "path": f"audit/{transition_id}.mp3",
                    "token": transition_token,
                })

            with self.runtime_engine.begin() as connection:
                connection.execute(sa.text(
                    "SELECT set_config('app.current_user_id',:actor,true)"
                ), {"actor": actor})
                connection.execute(sa.text("""
                    SELECT vervfy_storage.advance_upload(
                        :object,:token,'hold'
                    )
                """), {
                    "object": transition_id,
                    "token": transition_token,
                })
                connection.execute(sa.text("""
                    SELECT vervfy_storage.queue_account_storage_cleanup(:actor)
                """), {"actor": actor})

            with self.engine.connect() as connection:
                recorded = connection.execute(sa.text("""
                    SELECT object_id,state,error_code
                      FROM vervfy_storage.cleanup_jobs
                      WHERE object_id=ANY(:objects)
                """), {"objects": all_object_ids}).all()
            self.assertEqual(
                {
                    row.object_id: (row.state, row.error_code)
                    for row in recorded
                },
                {
                    object_ids[name]: ("held", reason)
                    for name, (_classification, _state, reason) in reasons.items()
                } | {transition_id: ("held", "object_on_hold")},
            )
        finally:
            with self.engine.begin() as connection:
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.cleanup_jobs
                     WHERE object_id=ANY(:objects)
                """), {"objects": all_object_ids})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.objects
                     WHERE id=ANY(:objects)
                """), {"objects": all_object_ids})

    def test_0067_b2_enqueue_records_nonready_source_reason(self):
        owner = uuid.uuid4().hex
        object_id = uuid.uuid4()
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES (
                    :owner,:username,:username,
                    'synthetic-password-hash',1
                )
            """), {"owner": owner, "username": f"audit-{owner[:12]}"})
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES (
                    :object,:owner,1024,:digest,'held',NULL,'audio/mpeg'
                )
            """), {
                "object": object_id,
                "owner": owner,
                "digest": "a" * 64,
            })
            connection.execute(sa.text(
                "DELETE FROM public.users WHERE id=:owner"
            ), {"owner": owner})
            item = connection.execute(sa.text("""
                SELECT i.source_state,i.status,i.failure_code
                  FROM vervfy_b2.account_deletion_items i
                  JOIN vervfy_b2.account_deletion_requests r
                    ON r.id=i.request_id
                 WHERE r.owner=:owner AND i.object_id=:object
            """), {"owner": owner, "object": object_id}).one()
        self.assertEqual(
            tuple(item), ("held", "held", "source_object_not_ready")
        )

    def test_0067_b2_retry_exhaustion_preserves_allowlisted_failure_code(self):
        request_id = uuid.uuid4()
        owner = uuid.uuid4().hex
        retry_item, claim_item = uuid.uuid4(), uuid.uuid4()
        retry_token = uuid.uuid4()
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_requests(id,owner,status)
                VALUES (:request,:owner,'processing')
            """), {"request": request_id, "owner": owner})
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_items(
                    request_id,object_id,object_key,provider_version_id,size,
                    digest,content_type,source_state,status,attempt_count,
                    lease_token,lease_expires_at,failure_code
                ) VALUES (
                    :request,:retry,:retry_key,'retry-version',
                    1024,:digest,'audio/mpeg','ready','leased',100,:token,
                    pg_catalog.clock_timestamp()+interval '1 minute',
                    'provider_rejected'
                ),(
                    :request,:claim,:claim_key,'claim-version',
                    1024,:digest,'audio/mpeg','ready','pending',100,NULL,NULL,
                    'identity_mismatch'
                )
            """), {
                "request": request_id,
                "retry": retry_item,
                "retry_key": f"media/{retry_item}",
                "claim": claim_item,
                "claim_key": f"media/{claim_item}",
                "digest": "a" * 64,
                "token": retry_token,
            })
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            connection.execute(sa.text("""
                UPDATE vervfy_b2.account_deletion_gate
                   SET enabled=true WHERE singleton
            """))

        try:
            with self.b2_worker_engine.begin() as connection:
                connection.execute(sa.text("""
                    SELECT vervfy_b2.retry_account_deletion_item(
                        :request,:object,:token,'provider_timeout',60
                    )
                """), {
                    "request": request_id,
                    "object": retry_item,
                    "token": retry_token,
                })
                connection.execute(sa.text("""
                    SELECT * FROM vervfy_b2.claim_account_deletion_items(10,60)
                """))

            with self.engine.connect() as connection:
                items = connection.execute(sa.text("""
                    SELECT object_id,status,failure_code
                      FROM vervfy_b2.account_deletion_items
                     WHERE request_id=:request
                """), {"request": request_id}).all()
            self.assertEqual(
                {row.object_id: (row.status, row.failure_code) for row in items},
                {
                    retry_item: ("held", "provider_timeout"),
                    claim_item: ("held", "identity_mismatch"),
                },
            )
        finally:
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_b2_deletion_owner"
                )
                connection.execute(sa.text("""
                    UPDATE vervfy_b2.account_deletion_gate
                       SET enabled=false WHERE singleton
                """))

    def test_0067_supabase_claim_refuses_both_protected_tenants(self):
        owners = (
            PROTECTED_OWNER,
            "9db0e131461940ec9d3fc22654e13346",
        )
        object_ids = {owner: uuid.uuid4() for owner in owners}
        protected_objects = list(object_ids.items()) + [
            (owners[0], uuid.uuid4()) for _ in range(65)
        ]
        protected_ids = [object_id for _, object_id in protected_objects]
        control_id = uuid.uuid4()
        all_ids = protected_ids + [control_id]
        try:
            with self.engine.begin() as connection:
                test_owners = owners + (uuid.uuid4().hex,)
                for index, owner in enumerate(test_owners):
                    connection.execute(sa.text("""
                        INSERT INTO public.users(
                            id,username,username_key,password_hash,created_at
                        ) VALUES (
                            :owner,:username,:username,
                            'synthetic-password-hash',1
                        )
                        ON CONFLICT(id) DO NOTHING
                    """), {
                        "owner": owner,
                        "username": f"claim-audit-{index}-{owner[:12]}",
                    })
                connection.execute(sa.text("""
                        INSERT INTO vervfy_storage.objects(
                            id,namespace_id,tenant_id,path,kind,classification,
                            state,reservation_token,upload_verified,reserved_bytes
                        ) VALUES (
                            :id,1,:owner,:path,'audio','managed','ready',
                            :token,true,1024
                        )
                    """), [
                    {
                        "id": object_id,
                        "owner": owner,
                        "path": f"audit/protected-{object_id}.mp3",
                        "token": uuid.uuid4(),
                    }
                    for owner, object_id in protected_objects
                ])
                connection.execute(sa.text("""
                    INSERT INTO vervfy_storage.objects(
                        id,namespace_id,tenant_id,path,kind,classification,state,
                        reservation_token,upload_verified,reserved_bytes
                    ) VALUES (
                        :id,1,:owner,:path,'audio','managed','ready',
                        :token,true,1024
                    )
                """), {
                    "id": control_id,
                    "owner": test_owners[-1],
                    "path": f"audit/control-{control_id}.mp3",
                    "token": uuid.uuid4(),
                })
                connection.execute(sa.text("""
                    INSERT INTO vervfy_storage.cleanup_jobs(
                        object_id,requested_by,state,available_at
                    )
                    SELECT id,tenant_id,'pending',
                           CASE WHEN tenant_id IN (:owner_a,:owner_b)
                                THEN pg_catalog.clock_timestamp()
                                     - interval '1 day'
                                ELSE pg_catalog.clock_timestamp()
                           END
                      FROM vervfy_storage.objects
                     WHERE id=ANY(:objects)
                """), {
                    "objects": all_ids,
                    "owner_a": owners[0],
                    "owner_b": owners[1],
                })
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                connection.execute(sa.text("""
                    UPDATE vervfy_storage.cleanup_gate
                       SET enabled=true WHERE singleton
                """))

            with self.storage_worker_engine.begin() as connection:
                claimed = connection.execute(sa.text("""
                    SELECT object_id FROM vervfy_storage.claim_next_cleanup()
                """)).scalar_one()

            with self.engine.connect() as connection:
                states = connection.execute(sa.text("""
                    SELECT object_id,state
                      FROM vervfy_storage.cleanup_jobs
                     WHERE object_id=ANY(:objects)
                """), {"objects": all_ids}).all()
            self.assertEqual(claimed, control_id)
            self.assertEqual(
                {
                    row.object_id: row.state
                    for row in states
                    if row.object_id in protected_ids
                },
                {object_id: "pending" for object_id in protected_ids},
            )
        finally:
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                connection.execute(sa.text("""
                    UPDATE vervfy_storage.cleanup_gate
                       SET enabled=false WHERE singleton
                """))
                connection.exec_driver_sql("RESET ROLE")
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.cleanup_jobs
                     WHERE object_id=ANY(:objects)
                """), {"objects": all_ids})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.objects
                     WHERE id=ANY(:objects)
                """), {"objects": all_ids})

    def test_database_trigger_rejects_deleting_protected_maintainer_account(self):
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES (
                    :owner,'protected-test','protected-test',
                    'synthetic-password-hash',1
                )
                ON CONFLICT(id) DO NOTHING
            """), {"owner": PROTECTED_OWNER})

        with self.assertRaises(sa.exc.DBAPIError):
            with self.engine.begin() as connection:
                connection.execute(sa.text(
                    "DELETE FROM public.users WHERE id=:owner"
                ), {"owner": PROTECTED_OWNER})

        with self.engine.connect() as connection:
            self.assertTrue(connection.execute(sa.text("""
                SELECT EXISTS(SELECT 1 FROM public.users WHERE id=:owner)
            """), {"owner": PROTECTED_OWNER}).scalar_one())

    def test_supabase_queue_function_rejects_both_protected_accounts(self):
        owner_a = "9db0e131461940ec9d3fc22654e13346"
        owners = (PROTECTED_OWNER, owner_a)
        object_ids = {owner: uuid.uuid4() for owner in owners}
        try:
            with self.engine.begin() as connection:
                for index, owner in enumerate(owners):
                    connection.execute(sa.text("""
                        INSERT INTO public.users(
                            id,username,username_key,password_hash,created_at
                        ) VALUES (
                            :owner,:username,:username,
                            'synthetic-password-hash',1
                        )
                        ON CONFLICT(id) DO NOTHING
                    """), {
                        "owner": owner,
                        "username": f"protected-queue-{index}",
                    })

            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                for owner in owners:
                    object_id = object_ids[owner]
                    connection.execute(sa.text("""
                        INSERT INTO vervfy_storage.objects(
                            id,namespace_id,tenant_id,path,kind,classification,
                            state,reservation_token,upload_verified,reserved_bytes
                        ) VALUES (
                            :id,1,:owner,:path,'audio','managed','ready',
                            :token,true,1024
                        )
                    """), {
                        "id": object_id,
                        "owner": owner,
                        "path": f"test/protected-{object_id}.mp3",
                        "token": uuid.uuid4(),
                    })

            for owner in owners:
                with self.assertRaises(sa.exc.DBAPIError):
                    with self.runtime_engine.begin() as connection:
                        connection.execute(sa.text("""
                            SELECT set_config('app.current_user_id',:owner,true)
                        """), {"owner": owner})
                        connection.execute(sa.text("""
                            SELECT vervfy_storage.queue_account_storage_cleanup(:owner)
                        """), {"owner": owner})

            with self.engine.connect() as connection:
                queued = connection.execute(sa.text("""
                    SELECT count(*) FROM vervfy_storage.cleanup_jobs
                     WHERE object_id = ANY(:object_ids)
                """), {"object_ids": list(object_ids.values())}).scalar_one()
            self.assertEqual(queued, 0)
        finally:
            with self.engine.begin() as connection:
                # Use the bootstrap superuser for teardown; the lifecycle role
                # intentionally lacks direct queue access.
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.cleanup_jobs
                     WHERE object_id = ANY(:object_ids)
                """), {"object_ids": list(object_ids.values())})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.objects
                     WHERE id = ANY(:object_ids)
                """), {"object_ids": list(object_ids.values())})

    def test_terminal_recovery_requires_reviewer_and_preserves_audited_identity(self):
        actor = uuid.uuid4().hex
        username = f"recovery-{actor[:12]}"
        storage_object = uuid.uuid4()
        legacy_object = uuid.uuid4()
        request_id = uuid.uuid4()
        b2_object = uuid.uuid4()
        mismatched_b2_object = uuid.uuid4()
        version_id = f"recovery-version-{uuid.uuid4().hex}"
        wrong_version = f"wrong-version-{uuid.uuid4().hex}"
        digest = "c" * 64
        storage_approval = None
        b2_approval = None

        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES (
                    :actor,:username,:username,
                    'synthetic-password-hash',1
                )
            """), {"actor": actor, "username": username})
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
            )
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reservation_token,upload_verified,reserved_bytes
                ) VALUES (
                    :id,1,:actor,:path,'audio','managed','ready',:token,true,1024
                )
            """), {
                "id": storage_object,
                "actor": actor,
                "path": f"recovery/{storage_object}.mp3",
                "token": uuid.uuid4(),
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.cleanup_jobs(
                    object_id,requested_by,state,attempts,error_code,
                    exhaustion_reason
                ) VALUES (
                    :id,:actor,'manual_review',8,'storage_timeout',
                    'attempt_limit_reached'
                )
            """), {"id": storage_object, "actor": actor})
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,tenant_id,path,kind,classification,state,
                    reservation_token,upload_verified,reserved_bytes
                ) VALUES (
                    :id,1,NULL,:path,'legacy','legacy','hold',NULL,false,1024
                )
            """), {
                "id": legacy_object,
                "path": f"legacy/ambiguous-{legacy_object}.mp3",
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_storage.cleanup_jobs(
                    object_id,requested_by,state,error_code
                ) VALUES (:id,NULL,'held','unsafe_object_state')
            """), {"id": legacy_object})
            connection.exec_driver_sql("RESET ROLE")

            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_requests(id,owner,status)
                VALUES (:request_id,:actor,'held')
            """), {"request_id": request_id, "actor": actor})
            connection.exec_driver_sql("RESET ROLE")
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES (
                    :id,:actor,1024,:digest,'ready',:version,'audio/mpeg'
                )
            """), [
                {
                    "id": b2_object,
                    "actor": actor,
                    "digest": digest,
                    "version": version_id,
                },
                {
                    "id": mismatched_b2_object,
                    "actor": actor,
                    "digest": digest,
                    "version": version_id,
                },
            ])
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_items(
                    request_id,object_id,object_key,provider_version_id,size,
                    digest,content_type,source_state,status,attempt_count,
                    failure_code
                ) VALUES (
                    :request_id,:object_id,:object_key,:version,1024,:digest,
                    'audio/mpeg','ready','held',100,'identity_mismatch'
                )
            """), [
                {
                    "request_id": request_id,
                    "object_id": b2_object,
                    "object_key": f"media/{b2_object}",
                    "version": version_id,
                    "digest": digest,
                },
                {
                    "request_id": request_id,
                    "object_id": mismatched_b2_object,
                    "object_key": f"media/{mismatched_b2_object}",
                    "version": wrong_version,
                    "digest": digest,
                },
            ])
            connection.exec_driver_sql("RESET ROLE")

        try:
            with self.assertRaises(sa.exc.DBAPIError):
                with self.migrator_engine.begin() as connection:
                    connection.execute(sa.text("""
                        SELECT vervfy_b2.approve_account_deletion_recovery(
                            :request_id,:object_id,'wrong-version-ticket',
                            'Ledger version mismatch must stay held'
                        )
                    """), {
                        "request_id": request_id,
                        "object_id": mismatched_b2_object,
                    })

            with self.migrator_engine.begin() as connection:
                storage_approval = connection.execute(sa.text("""
                    SELECT vervfy_storage.approve_cleanup_recovery(
                        :object_id,'review-ticket-1',
                        'Reviewed terminal cleanup item'
                    )
                """), {"object_id": storage_object}).scalar_one()
                b2_approval = connection.execute(sa.text("""
                    SELECT vervfy_b2.approve_account_deletion_recovery(
                        :request_id,:object_id,'review-ticket-2',
                        'Reviewed exact B2 version'
                    )
                """), {
                    "request_id": request_id,
                    "object_id": b2_object,
                }).scalar_one()

            for schema, sql, parameters in (
                (
                    "vervfy_storage",
                    "SELECT vervfy_storage.approve_cleanup_recovery("
                    ":object_id,'runtime-ticket','Runtime cannot approve')",
                    {"object_id": storage_object},
                ),
                (
                    "vervfy_b2",
                    "SELECT vervfy_b2.approve_account_deletion_recovery("
                    ":request_id,:object_id,'runtime-ticket',"
                    "'Runtime cannot approve')",
                    {"request_id": request_id, "object_id": b2_object},
                ),
            ):
                with self.subTest(schema=schema):
                    with self.assertRaises(sa.exc.DBAPIError):
                        with self.runtime_engine.begin() as connection:
                            connection.execute(sa.text(sql), parameters)

            with self.assertRaises(sa.exc.DBAPIError):
                with self.migrator_engine.begin() as connection:
                    connection.execute(sa.text("""
                        SELECT vervfy_storage.approve_cleanup_recovery(
                            :object_id,'legacy-ticket',
                            'Ambiguous legacy object review'
                        )
                    """), {"object_id": legacy_object})

            with self.engine.connect() as connection:
                storage_row = connection.execute(sa.text("""
                    SELECT j.state,j.recovery_attempts,j.recovery_approval_id,
                           a.approved_by,a.object_path,a.attempt_limit,
                           a.attempts_used,e.event_type
                      FROM vervfy_storage.cleanup_jobs j
                      JOIN vervfy_storage.cleanup_recovery_approvals a
                        ON a.id=j.recovery_approval_id
                      JOIN vervfy_storage.cleanup_recovery_events e
                        ON e.approval_id=a.id AND e.event_type='approved'
                     WHERE j.object_id=:object_id
                """), {"object_id": storage_object}).one()
                legacy_state = connection.execute(sa.text("""
                    SELECT state FROM vervfy_storage.cleanup_jobs
                     WHERE object_id=:object_id
                """), {"object_id": legacy_object}).scalar_one()
                b2_row = connection.execute(sa.text("""
                    SELECT i.status,i.recovery_attempts,i.provider_version_id,
                           a.approved_by,a.provider_version_id,a.attempt_limit,
                           a.attempts_used,e.event_type
                      FROM vervfy_b2.account_deletion_items i
                      JOIN vervfy_b2.account_deletion_recovery_approvals a
                        ON a.id=i.recovery_approval_id
                      JOIN vervfy_b2.account_deletion_recovery_events e
                        ON e.approval_id=a.id AND e.event_type='approved'
                     WHERE i.request_id=:request_id AND i.object_id=:object_id
                """), {
                    "request_id": request_id,
                    "object_id": b2_object,
                }).one()
                mismatched_row = connection.execute(sa.text("""
                    SELECT status,recovery_approval_id
                      FROM vervfy_b2.account_deletion_items
                     WHERE request_id=:request_id AND object_id=:object_id
                """), {
                    "request_id": request_id,
                    "object_id": mismatched_b2_object,
                }).one()
                gates = connection.execute(sa.text("""
                    SELECT (SELECT enabled FROM vervfy_storage.cleanup_gate
                             WHERE singleton),
                           (SELECT enabled FROM vervfy_b2.account_deletion_gate
                             WHERE singleton)
                """)).one()

            self.assertEqual(storage_row.state, "pending")
            self.assertEqual(storage_row.recovery_attempts, 0)
            self.assertEqual(storage_row.recovery_approval_id, storage_approval)
            self.assertEqual(storage_row.approved_by, "vervfy_prod_migrator")
            self.assertEqual(storage_row.object_path, f"recovery/{storage_object}.mp3")
            self.assertEqual(storage_row.attempt_limit, 3)
            self.assertEqual(storage_row.attempts_used, 0)
            self.assertEqual(storage_row.event_type, "approved")
            self.assertEqual(legacy_state, "held")
            self.assertEqual(b2_row.status, "retry")
            self.assertEqual(b2_row.recovery_attempts, 0)
            self.assertEqual(b2_row.provider_version_id, version_id)
            self.assertEqual(b2_row.approved_by, "vervfy_prod_migrator")
            self.assertEqual(b2_row.attempt_limit, 3)
            self.assertEqual(b2_row.attempts_used, 0)
            self.assertEqual(b2_row.event_type, "approved")
            self.assertEqual(tuple(mismatched_row), ("held", None))
            self.assertEqual(tuple(gates), (False, False))
        finally:
            with self.engine.begin() as connection:
                if storage_approval is not None:
                    connection.execute(sa.text("""
                        DELETE FROM vervfy_storage.cleanup_recovery_events
                         WHERE approval_id=:approval
                    """), {"approval": storage_approval})
                    connection.execute(sa.text("""
                        DELETE FROM vervfy_storage.cleanup_recovery_approvals
                         WHERE id=:approval
                    """), {"approval": storage_approval})
                if b2_approval is not None:
                    connection.execute(sa.text("""
                        DELETE FROM vervfy_b2.account_deletion_recovery_events
                         WHERE approval_id=:approval
                    """), {"approval": b2_approval})
                    connection.execute(sa.text("""
                        DELETE FROM vervfy_b2.account_deletion_recovery_approvals
                         WHERE id=:approval
                    """), {"approval": b2_approval})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.cleanup_jobs
                     WHERE object_id = ANY(:ids)
                """), {"ids": [storage_object, legacy_object]})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.objects
                     WHERE id = ANY(:ids)
                """), {"ids": [storage_object, legacy_object]})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_b2.account_deletion_items
                     WHERE request_id=:request_id
                """), {"request_id": request_id})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_b2.account_deletion_requests
                     WHERE id=:request_id
                """), {"request_id": request_id})

    def test_unprotected_owner_and_held_parent_claims_without_direct_table_access(self):
        pending_request, held_request, protected_request = (
            uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        )
        pending_item, eligible_item, held_item, protected_item = (
            uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        )
        owner_a_pending = uuid.uuid4()
        pending_owner, held_owner = str(uuid.uuid4()), str(uuid.uuid4())
        digest = "a" * 64

        with self.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE vervfy_b2_deletion_owner")
            connection.execute(
                sa.text("""
                    INSERT INTO vervfy_b2.account_deletion_requests(id,owner,status)
                    VALUES
                      (:pending_request,:pending_owner,'pending'),
                      (:held_request,:held_owner,'held'),
                      (:protected_request,:protected_owner,'pending')
                """),
                {
                    "pending_request": pending_request,
                    "pending_owner": pending_owner,
                    "held_request": held_request,
                    "held_owner": held_owner,
                    "protected_request": protected_request,
                    "protected_owner": PROTECTED_OWNER,
                },
            )
            connection.execute(
                sa.text("""
                    INSERT INTO vervfy_b2.account_deletion_items(
                        request_id,object_id,object_key,provider_version_id,
                        size,digest,content_type,source_state,status,
                        failure_code
                    ) VALUES
                      (:pending_request,:pending_item,:pending_key,'version-a',
                       1024,:digest,'audio/mpeg','ready','pending',NULL),
                      (:held_request,:eligible_item,:eligible_key,'version-b',
                       1024,:digest,'audio/mpeg','ready','pending',NULL),
                      (:held_request,:held_item,:held_key,'version-c',
                       1024,:digest,'audio/mpeg','ready','held','manual_review'),
                      (:protected_request,:protected_item,:protected_key,
                       'protected-version',1024,:digest,'audio/mpeg','ready',
                       'pending',NULL),
                      (:owner_a_request,:owner_a_item,:owner_a_key,
                       'owner-a-pending-version',1024,:digest,'audio/mpeg',
                       'ready','pending',NULL)
                """),
                {
                    "pending_request": pending_request,
                    "pending_item": pending_item,
                    "pending_key": f"media/{pending_item}",
                    "held_request": held_request,
                    "eligible_item": eligible_item,
                    "eligible_key": f"media/{eligible_item}",
                    "held_item": held_item,
                    "held_key": f"media/{held_item}",
                    "protected_request": protected_request,
                    "protected_item": protected_item,
                    "protected_key": f"media/{protected_item}",
                    "owner_a_request": self.owner_a_request,
                    "owner_a_item": owner_a_pending,
                    "owner_a_key": f"media/{owner_a_pending}",
                    "digest": digest,
                },
            )

        for table in (
            "account_deletion_gate",
            "account_deletion_requests",
            "account_deletion_items",
        ):
            with self.engine.connect() as connection:
                self.assertFalse(
                    connection.execute(sa.text("""
                        SELECT has_table_privilege(
                            'b2_deletion_worker',:table,'SELECT'
                        ) OR has_table_privilege(
                            'b2_deletion_worker',:table,'UPDATE'
                        ) OR has_table_privilege(
                            'b2_deletion_worker',:table,'INSERT'
                        ) OR has_table_privilege(
                            'b2_deletion_worker',:table,'DELETE'
                        ) OR has_table_privilege(
                            'b2_deletion_worker',:table,'TRUNCATE'
                        ) OR has_table_privilege(
                            'b2_deletion_worker',:table,'REFERENCES'
                        ) OR has_table_privilege(
                            'b2_deletion_worker',:table,'TRIGGER'
                        )
                    """),
                        {"table": f"vervfy_b2.{table}"},
                    ).scalar_one()
                )

        with self.assertRaises(sa.exc.DBAPIError), self.worker_engine.begin() as connection:
            connection.exec_driver_sql(
                "SELECT * FROM vervfy_b2.claim_account_deletion_items(5,600)"
            )

        with self.migrator_engine.begin() as connection:
            connection.exec_driver_sql(
                "SELECT vervfy_b2.set_account_deletion_enabled(true)"
            )
        try:
            with self.worker_engine.begin() as connection:
                claimed = connection.execute(sa.text("""
                    SELECT request_id,object_id
                    FROM vervfy_b2.claim_account_deletion_items(5,600)
                """)).all()
            self.assertEqual(
                {(row.request_id, row.object_id) for row in claimed},
                {
                    (pending_request, pending_item),
                    (held_request, eligible_item),
                },
            )
            with self.engine.connect() as connection:
                item_states = connection.execute(sa.text("""
                    SELECT object_id,status,attempt_count,lease_token,
                           lease_expires_at
                    FROM vervfy_b2.account_deletion_items
                    WHERE object_id IN (
                        :pending_item,:eligible_item,:held_item,:protected_item,
                        :owner_a_pending
                    )
                """), {
                    "pending_item": pending_item,
                    "eligible_item": eligible_item,
                    "held_item": held_item,
                    "protected_item": protected_item,
                    "owner_a_pending": owner_a_pending,
                }).all()
                states = {row.object_id: tuple(row[1:]) for row in item_states}
                self.assertEqual(states[pending_item][:2], ("leased", 1))
                self.assertEqual(states[eligible_item][:2], ("leased", 1))
                self.assertEqual(states[held_item][:2], ("held", 0))
                self.assertEqual(
                    states[protected_item],
                    ("pending", 0, None, None),
                )
                self.assertEqual(
                    states[owner_a_pending],
                    ("pending", 0, None, None),
                )
                parent_states = dict(connection.execute(sa.text("""
                    SELECT id,status
                    FROM vervfy_b2.account_deletion_requests
                    WHERE id IN (:pending_request,:held_request)
                """), {
                    "pending_request": pending_request,
                    "held_request": held_request,
                }).all())
                self.assertEqual(parent_states[pending_request], "processing")
                self.assertEqual(parent_states[held_request], "processing")
        finally:
            with self.migrator_engine.begin() as connection:
                connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(false)"
                )

    def test_gate_changes_serialize_with_migration_lock(self):
        with self.engine.connect() as migration_connection:
            migration_transaction = migration_connection.begin()
            try:
                migration_connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_b2_deletion_owner"
                )
                migration_connection.exec_driver_sql(
                    MIGRATION["GATE_WRITE_LOCK_SQL"]
                )
                migration_connection.exec_driver_sql("RESET ROLE")

                with self.assertRaises(sa.exc.DBAPIError):
                    with self.migrator_engine.begin() as gate_connection:
                        gate_connection.exec_driver_sql(
                            "SET LOCAL lock_timeout='100ms'"
                        )
                        gate_connection.exec_driver_sql(
                            "SELECT vervfy_b2.set_account_deletion_enabled(true)"
                        )
            finally:
                migration_transaction.rollback()

        with self.engine.connect() as verification_connection:
            enabled = verification_connection.execute(sa.text("""
                SELECT enabled
                FROM vervfy_b2.account_deletion_gate
                WHERE singleton
            """)).scalar_one()
        self.assertFalse(enabled)

        try:
            with self.migrator_engine.begin() as gate_connection:
                self.assertTrue(
                    gate_connection.exec_driver_sql(
                        "SELECT vervfy_b2.set_account_deletion_enabled(true)"
                    ).scalar_one()
                )
        finally:
            with self.migrator_engine.begin() as gate_connection:
                gate_connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(false)"
                )

    def test_0066_reclaims_expired_lease_and_rejects_old_token(self):
        request_id, object_id = uuid.uuid4(), uuid.uuid4()
        owner = uuid.uuid4().hex
        old_token = uuid.uuid4()
        digest = "c" * 64

        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_requests(
                    id,owner,status
                ) VALUES (:request,:owner,'processing')
            """), {"request": request_id, "owner": owner})
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.objects(
                    id,owner,size,digest,state,version,content_type
                ) VALUES (
                    :object,:owner,1024,:digest,'ready',
                    'expired-lease-version','audio/mpeg'
                )
            """), {
                "object": object_id,
                "owner": owner,
                "digest": digest,
            })
            connection.execute(sa.text("""
                INSERT INTO vervfy_b2.account_deletion_items(
                    request_id,object_id,object_key,provider_version_id,size,
                    digest,content_type,source_state,status,attempt_count,
                    lease_token,lease_expires_at
                ) VALUES (
                    :request,:object,:object_key,'expired-lease-version',
                    1024,:digest,'audio/mpeg','ready','leased',4,:token,
                    pg_catalog.clock_timestamp()-interval '1 second'
                )
            """), {
                "request": request_id,
                "object": object_id,
                "object_key": f"media/{object_id}",
                "digest": digest,
                "token": old_token,
            })

        with self.migrator_engine.begin() as connection:
            connection.exec_driver_sql(
                "SELECT vervfy_b2.set_account_deletion_enabled(true)"
            )
        try:
            with self.worker_engine.begin() as connection:
                claimed = connection.execute(sa.text("""
                    SELECT request_id,object_id,attempt_count,lease_token
                      FROM vervfy_b2.claim_account_deletion_items(5,60)
                     WHERE request_id=:request AND object_id=:object
                """), {"request": request_id, "object": object_id}).one()

            self.assertEqual(claimed.request_id, request_id)
            self.assertEqual(claimed.object_id, object_id)
            self.assertEqual(claimed.attempt_count, 5)
            self.assertNotEqual(claimed.lease_token, old_token)

            with self.engine.connect() as connection:
                row = connection.execute(sa.text("""
                    SELECT status,attempt_count,failure_code,lease_token,
                           lease_expires_at,recovery_attempts
                      FROM vervfy_b2.account_deletion_items
                     WHERE request_id=:request AND object_id=:object
                """), {"request": request_id, "object": object_id}).one()
            self.assertEqual(row.status, "leased")
            self.assertEqual(row.attempt_count, 5)
            self.assertEqual(row.failure_code, "lease_expired")
            self.assertEqual(row.lease_token, claimed.lease_token)
            self.assertGreater(row.lease_expires_at, datetime.now(UTC))
            self.assertEqual(row.recovery_attempts, 0)

            with self.assertRaises(sa.exc.DBAPIError):
                with self.worker_engine.begin() as connection:
                    connection.execute(sa.text("""
                        SELECT vervfy_b2.retry_account_deletion_item(
                            :request,:object,:old_token,
                            'provider_timeout',5
                        )
                    """), {
                        "request": request_id,
                        "object": object_id,
                        "old_token": old_token,
                    })
        finally:
            with self.migrator_engine.begin() as connection:
                connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(false)"
                )
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_b2_deletion_owner"
                )
                connection.execute(sa.text("""
                    DELETE FROM vervfy_b2.account_deletion_items
                     WHERE request_id=:request
                """), {"request": request_id})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_b2.account_deletion_requests
                     WHERE id=:request
                """), {"request": request_id})

    def test_gate_lock_waits_for_an_inflight_worker_claim_transaction(self):
        with self.migrator_engine.begin() as connection:
            connection.exec_driver_sql(
                "SELECT vervfy_b2.set_account_deletion_enabled(true)"
            )

        worker_connection = self.worker_engine.connect()
        worker_transaction = worker_connection.begin()
        migration_connection = self.engine.connect()
        migration_transaction = migration_connection.begin()
        try:
            worker_connection.exec_driver_sql(
                "SELECT * FROM vervfy_b2.claim_account_deletion_items(1,600)"
            ).all()
            migration_connection.exec_driver_sql(
                "SET LOCAL ROLE vervfy_b2_deletion_owner"
            )
            migration_connection.exec_driver_sql(
                "SET LOCAL lock_timeout='100ms'"
            )
            with self.assertRaises(sa.exc.DBAPIError):
                migration_connection.exec_driver_sql(MIGRATION["GATE_WRITE_LOCK_SQL"])
        finally:
            if migration_transaction.is_active:
                migration_transaction.rollback()
            if worker_transaction.is_active:
                worker_transaction.rollback()
            migration_connection.close()
            worker_connection.close()
            with self.migrator_engine.begin() as connection:
                connection.exec_driver_sql(
                    "SELECT vervfy_b2.set_account_deletion_enabled(false)"
                )
