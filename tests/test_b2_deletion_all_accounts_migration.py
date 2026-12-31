"""Disposable PostgreSQL coverage for global claims and maintainer protection."""

from __future__ import annotations

import os
from runpy import run_path
import sys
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

    def test_database_trigger_rejects_deleting_protected_maintainer_account(self):
        with self.engine.begin() as connection:
            connection.execute(sa.text("""
                INSERT INTO public.users(
                    id,username,username_key,password_hash,created_at
                ) VALUES (
                    :owner,'protected-test','protected-test',
                    'synthetic-password-hash',1
                )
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
