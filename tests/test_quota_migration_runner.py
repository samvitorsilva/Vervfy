"""Only disposable Unix-socket PostgreSQL; no production target is constructed."""

import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
import test_staging_migrations as fixtures
from sqlalchemy.orm import Session

from migration_snapshot import copy_migration_snapshot
from scripts import storage_quota_migration as runner
from scripts.recording_claim_reconciliation import inspect_claims


class QuotaMigrationGuards(unittest.TestCase):
    def test_boundary_and_missing_writer_confirmation(self):
        with self.assertRaisesRegex(
            runner.core.MigrationBlocked, "exact 0040 to 0041 migration boundary"
        ):
            runner.validate_chain()
        with tempfile.TemporaryDirectory(prefix="vervfy-quota-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                runner.core.ROOT, root, "0058_storage_cleanup_api_permissions"
            )
            with patch.object(runner.core, "ROOT", root):
                runner.validate_chain()
                with self.assertRaisesRegex(
                    runner.core.MigrationBlocked, "Pause writes"
                ):
                    runner.run(object(), upgrade=True)


class QuotaMigrationPostgresTests(unittest.TestCase):
    migration_target = runner.START
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.migrator = sa.create_engine(cls.url.set(username="migration_owner"))
        cls.addClassCleanup(cls.migrator.dispose)
        with cls.engine.begin() as c:
            for i, (actor, track, played) in enumerate(
                [
                    ("a", "embedded", "2025-12-31T23:59:59+00:00"),
                    ("a", "embedded", "2026-01-01T00:00:00+00:00"),
                    ("a", "user", "2026-11-01T00:00:00+00:00"),
                    ("a", "user", "2026-11-02T00:00:00+00:00"),
                    ("a", "embedded", "2026-12-01T00:00:00+00:00"),
                    ("b", "track-b", "2026-12-01T00:00:00+00:00"),
                ]
            ):
                c.execute(
                    sa.text(
                        "INSERT INTO track_listens(id,user_id,track_id,played_at) VALUES(:id,:actor,:track,:played)"
                    ),
                    {
                        "id": f"listen-{i}",
                        "actor": actor,
                        "track": track,
                        "played": datetime.fromisoformat(played).timestamp(),
                    },
                )
            c.exec_driver_sql(
                "INSERT INTO auth_sessions VALUES ('synthetic-session','a',1,9999999999)"
            )

    def summary(self, connection):
        # Baseline revisions predate listened_seconds (revision 0055).
        year_start = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
        year_end = datetime(2027, 1, 1, tzinfo=UTC).timestamp()
        result = {}
        for actor in ("a", "b"):
            connection.execute(
                sa.text("SELECT set_config('app.current_user_id', :actor, true)"),
                {"actor": actor},
            )
            count = connection.execute(
                sa.text("""
                    SELECT count(*)
                    FROM track_listens
                    WHERE user_id = :actor
                      AND played_at >= :year_start
                      AND played_at < :year_end
                """),
                {"actor": actor, "year_start": year_start, "year_end": year_end},
            ).scalar_one()
            result[actor] = {"year": {"playCount": count}}
        return result

    def test_upgrade_preserves_full_rows_and_wrapped(self):
        with (
            self.migrator.connect() as c,
            patch.dict(os.environ, {"DATABASE_URL": self.migration_url}),
        ):
            tx = c.begin()
            try:
                before = runner.snapshot(c)
                wrapped = self.summary(c)
                self.assertEqual(wrapped["a"]["year"]["playCount"], 4)
                self.assertEqual(wrapped["b"]["year"]["playCount"], 1)
                runner.apply_upgrade(c)
                self.assertEqual(runner.snapshot(c), before)
                self.assertEqual(self.summary(c), wrapped)
                self.assertEqual(
                    c.exec_driver_sql(
                        "SELECT version_num FROM alembic_version"
                    ).scalar_one(),
                    runner.TARGET,
                )
            finally:
                tx.rollback()
        with self.migrator.connect() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one(),
                runner.START,
            )
            self.assertIsNone(
                c.exec_driver_sql(
                    "SELECT to_regclass('vervfy_storage.recording_claims')"
                ).scalar_one()
            )

    def test_postflight_failure_rolls_back_entire_upgrade(self):
        with (
            self.migrator.connect() as c,
            patch.dict(os.environ, {"DATABASE_URL": self.migration_url}),
        ):
            before = runner.snapshot(c)
            c.rollback()
            with (
                self.assertRaisesRegex(RuntimeError, "synthetic failure"),
                c.begin(),
                patch.object(
                    runner.core,
                    "_check_storage_acl_inventory",
                    side_effect=RuntimeError("synthetic failure"),
                ),
            ):
                runner.apply_upgrade(c)
            self.assertEqual(runner.snapshot(c), before)
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one(),
                runner.START,
            )

    def test_history_mutation_is_detected_and_rolled_back(self):
        original_upgrade = runner.command.upgrade

        def corrupt_history(config, revision):
            original_upgrade(config, revision)
            connection = config.attributes["connection"]
            connection.execute(
                sa.text("SELECT set_config('app.current_user_id','a',true)")
            )
            connection.exec_driver_sql(
                "UPDATE track_listens SET played_at=1 WHERE id='listen-0'"
            )

        with (
            self.migrator.connect() as c,
            patch.dict(os.environ, {"DATABASE_URL": self.migration_url}),
        ):
            before = runner.snapshot(c)
            c.rollback()
            with (
                self.assertRaisesRegex(runner.core.MigrationBlocked, "data changed"),
                c.begin(),
                patch.object(runner.command, "upgrade", side_effect=corrupt_history),
            ):
                runner.apply_upgrade(c)
            self.assertEqual(runner.snapshot(c), before)
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one(),
                runner.START,
            )


class ClaimReconciliationPostgresTests(unittest.TestCase):
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.migrator = sa.create_engine(cls.url.set(username="migration_owner"))
        cls.addClassCleanup(cls.migrator.dispose)
        with cls.engine.begin() as c:
            c.exec_driver_sql(
                "INSERT INTO vervfy_storage.recording_claims(tenant_id,content_id,title,artist,duration) VALUES ('a','embedded','t','r',10),('b','embedded','t','r',10),('a','missing-content','t','r',20)"
            )

    def test_readonly_triage_preserves_claims_and_tenant_isolation(self):
        with self.migrator.connect() as c, c.begin():
            c.exec_driver_sql("SET TRANSACTION READ ONLY")
            report = inspect_claims(c)
            result = {(r["tenant_id"], r["content_id"]): r for r in report}
            self.assertEqual(
                result["a", "embedded"]["status"], "track-present-needs-verification"
            )
            self.assertEqual(result["b", "embedded"]["status"], "unresolved-held")
            self.assertEqual(
                result["a", "missing-content"]["status"], "unresolved-held"
            )
            self.assertTrue(all(not row["safe_to_release"] for row in report))
            self.assertEqual(inspect_claims(c), report)
        with (
            self.migrator.connect() as c,
            c.begin(),
            self.assertRaisesRegex(RuntimeError, "read-only"),
        ):
            inspect_claims(c)
