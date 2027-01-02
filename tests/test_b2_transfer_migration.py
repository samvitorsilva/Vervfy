"""0041→0042 preservation tests use only disposable local PostgreSQL."""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
import test_staging_migrations as fixtures
from alembic.config import Config
from sqlalchemy.orm import Session

from alembic import command
from migration_snapshot import copy_migration_snapshot
from scripts import b2_transfer_migration as runner


class B2TransferMigrationGuards(unittest.TestCase):
    def test_postflight_accepts_valid_transfer_classifications(self):
        source = Path(runner.__file__).read_text()
        self.assertIn(
            "purpose NOT IN ('legacy','verification','playback')",
            source,
        )
        self.assertNotIn("legacy != total_egress", source)

    def test_exact_source_and_guarded_upgrade_requirements(self):
        with self.assertRaisesRegex(
            runner.core.MigrationBlocked, "Local history must end at reviewed 0042"
        ):
            runner.validate_chain()
        with tempfile.TemporaryDirectory(
            prefix="vervfy-b2-transfer-history-test-"
        ) as directory:
            root = Path(directory)
            copy_migration_snapshot(
                runner.core.ROOT, root, "0062_b2_deletion_all_accounts"
            )
            with patch.object(runner.core, "ROOT", root):
                runner.validate_chain()
                with self.assertRaisesRegex(
                    runner.core.MigrationBlocked, "Pause writes"
                ):
                    runner.run(object(), operation="upgrade")

    def test_0041_keeps_auth_sessions_present(self):
        # 0041 raises storage quotas and adds recording claims; it does not
        # drop or alter auth_sessions, which originated in 0032.
        self.assertIn(runner.START, runner.core.AUTH_SESSIONS_PRESENT_REVISIONS)


class B2TransferMigrationPostgresTests(unittest.TestCase):
    migration_target = runner.START
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.migrator = sa.create_engine(cls.url.set(username="migration_owner"))
        cls.addClassCleanup(cls.migrator.dispose)
        with cls.engine.begin() as c:
            for i, (actor, track, played) in enumerate([
                ("a", "embedded", "2026-12-01T00:00:00+00:00"),
                ("a", "embedded", "2026-12-02T00:00:00+00:00"),
                ("b", "track-b", "2026-12-01T00:00:00+00:00"),
            ]):
                c.execute(sa.text(
                    "INSERT INTO track_listens(id,user_id,track_id,played_at) VALUES(:id,:actor,:track,:played)"
                ), {"id": f"wrapped-{i}", "actor": actor, "track": track,
                    "played": datetime.fromisoformat(played).timestamp()})
            c.exec_driver_sql("""
                INSERT INTO vervfy_storage.namespaces
                VALUES (1,gen_random_uuid(),'synthetic','https://vervfy.invalid','synthetic',false)
            """)
            storage_object_id = uuid.uuid4()
            c.execute(sa.text("""
                INSERT INTO vervfy_storage.objects(
                    id,namespace_id,path,kind,classification,state,upload_verified,reserved_bytes
                ) VALUES(:id,1,'legacy/held.mp3','legacy','legacy','hold',false,10)
            """), {"id": storage_object_id})
            c.execute(sa.text("""
                INSERT INTO vervfy_storage.cleanup_jobs(object_id,requested_by,state)
                VALUES(:id,NULL,'held')
            """), {"id": storage_object_id})
            audio_id, art_id, held_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            c.execute(sa.text("""
                INSERT INTO vervfy_b2.objects(id,owner,size,digest,state,version,content_type)
                VALUES (:id,'a',4,:digest,'ready','audio-v1','audio/mpeg'),
                       (:art,'a',3,:art_digest,'ready','art-v1','image/jpeg'),
                       (:held,'b',5,:held_digest,'held',NULL,'audio/mpeg')
            """), {"id": audio_id, "digest": "a"*64, "art": art_id,
                   "art_digest": "b"*64, "held": held_id, "held_digest": "c"*64})
            c.execute(sa.text("INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id) VALUES('a','embedded',:id)"), {"id": audio_id})
            c.execute(sa.text("INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id) VALUES('a','embedded',:id)"), {"id": art_id})
            c.execute(sa.text("INSERT INTO vervfy_b2.egress(id,owner,bytes) VALUES(:id,'a',4)"), {"id": uuid.uuid4()})
        cls.migration_url = cls.url.set(username="migration_owner").render_as_string(hide_password=False)

    def wrapped(self, connection):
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

    def test_upgrade_preserves_accounts_wrapped_artwork_mappings_and_held_bytes(self):
        with self.migrator.connect() as c, patch.dict(os.environ, {"DATABASE_URL": self.migration_url}):
            tx = c.begin()
            try:
                # Production may intentionally activate B2 after its reviewed
                # defaults are installed. The transfer migration preserves it.
                c.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
                c.exec_driver_sql("UPDATE vervfy_b2.policy SET enabled=true WHERE id=1")
                c.exec_driver_sql("RESET ROLE")
                before, wrapped = runner.snapshot(c), self.wrapped(c)
                self.assertEqual(wrapped["a"]["year"]["playCount"], 2)
                self.assertEqual(wrapped["b"]["year"]["playCount"], 1)
                runner.apply_upgrade(c)
                self.assertEqual(runner.snapshot(c), before)
                self.assertEqual(self.wrapped(c), wrapped)
                self.assertEqual(c.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), runner.TARGET)
                self.assertTrue(c.exec_driver_sql("SELECT enabled FROM vervfy_b2.policy WHERE id=1").scalar_one())
                self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM vervfy_b2.objects WHERE state='held'").scalar_one(), 1)
                c.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
                self.assertEqual(
                    c.exec_driver_sql(
                        "SELECT count(*) FROM vervfy_b2.artwork_objects"
                    ).scalar_one(),
                    1,
                )
                c.exec_driver_sql("RESET ROLE")
            finally:
                tx.rollback()

    def test_postflight_failure_rolls_back_revision_and_legacy_purpose(self):
        with self.migrator.connect() as c, patch.dict(os.environ, {"DATABASE_URL": self.migration_url}):
            before = runner.snapshot(c)
            c.rollback()
            with self.assertRaisesRegex(runner.core.MigrationBlocked, "Postflight"), c.begin():
                c.exec_driver_sql("LOCK TABLE public.alembic_version IN SHARE MODE")
                config = Config(str(fixtures.ROOT / "alembic.ini"))
                config.attributes.update(connection=c, vervfy_production_migration_runner=True)
                command.upgrade(config, runner.TARGET)
                runner.verify_postflight(c, expected_revision=runner.START)
            self.assertEqual(runner.snapshot(c), before)
            self.assertEqual(c.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), runner.START)
            self.assertNotIn("purpose", {column["name"] for column in sa.inspect(c).get_columns("egress", schema="vervfy_b2")})


if __name__ == "__main__":
    unittest.main()
