"""PostgreSQL regression coverage for managed Storage cleanup claim guards."""

import importlib.util
import os
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_PATH = ROOT / "tests" / "test_staging_migrations.py"
_SPEC = importlib.util.spec_from_file_location(
    "_vervfy_staging_cleanup_fixture", _FIXTURE_PATH
)
_FIXTURE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_FIXTURE)
StagingPostgresTests = _FIXTURE.StagingPostgresTests


class CleanupClaimGuardPostgresTests(unittest.TestCase):
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)
        # The shared fixture currently stops its explicit head upgrade at 0056.
        # Apply 0057 separately so this test exercises the actual new revision.
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": cls.migration_url,
                "MIGRATION_DATABASE_URL": cls.migration_url,
            },
        ):
            command.upgrade(
                Config(str(ROOT / "alembic.ini")),
                "0057_cleanup_integrity_claim_guards",
            )

    def test_cleanup_claims_only_verified_unreferenced_objects(self):
        object_ids = [uuid.uuid4() for _ in range(6)]
        reservation_tokens = [uuid.uuid4() for _ in range(6)]
        paths = [f"cleanup-guard/{object_id}.mp3" for object_id in object_ids]
        digests = ["a" * 64, None, "b" * 64, "c" * 64, "d" * 64, "f" * 64]
        integrity = ["unknown", "verified", "verified", "verified", "verified", "verified"]
        namespace_uuid = "00000000-0000-4000-8000-000000000057"
        claim_ids = [f"cleanup-guard-claim-{uuid.uuid4().hex}" for _ in range(2)]

        worker_engine = sa.create_engine(
            self.url.set(username="storage_cleanup_worker")
        )
        try:
            with self.engine.begin() as connection:
                connection.execute(sa.text("""
                    INSERT INTO vervfy_storage.namespaces(
                        id,namespace_id,environment,endpoint,bucket,
                        physical_cleanup_enabled
                    ) VALUES (
                        1,:namespace_uuid,'disposable-test',
                        'https://vervfy.invalid','synthetic',false
                    )
                    ON CONFLICT (id) DO NOTHING
                """), {"namespace_uuid": namespace_uuid})
                for index, object_id in enumerate(object_ids):
                    connection.execute(sa.text("""
                        INSERT INTO vervfy_storage.objects(
                            id,namespace_id,tenant_id,path,kind,classification,state,
                            reservation_token,upload_verified,reserved_bytes,
                            expected_sha256,integrity_state
                        ) VALUES (
                            :object_id,1,'a',:path,'audio','managed','ready',
                            :reservation_token,true,9,:digest,:integrity
                        )
                    """), {
                        "object_id": object_id,
                        "path": paths[index],
                        "reservation_token": reservation_tokens[index],
                        "digest": digests[index],
                        "integrity": integrity[index],
                    })
                    if index < 5:
                        connection.execute(sa.text("""
                            INSERT INTO vervfy_storage.cleanup_jobs(
                                object_id,requested_by,state
                            ) VALUES (:object_id,'a','pending')
                        """), {"object_id": object_id})

                # Complete claims are protected by object ID; uploaded claims
                # are also protected by path, even when their object ID differs.
                for claim_index, (object_id, path) in enumerate((
                    (object_ids[2], paths[2]),
                    (object_ids[5], paths[3]),
                )):
                    connection.execute(sa.text("""
                        INSERT INTO vervfy_storage.recording_claims(
                            tenant_id,content_id,title,artist,duration,state,
                            provider_id,object_id,object_path,reservation_token,
                            size_bytes,sha256,content_type
                        ) VALUES (
                            'a',:content_id,'title','artist',1,:state,'supabase',
                            :object_id,:path,:reservation_token,9,:digest,'audio/mpeg'
                        )
                    """), {
                        "content_id": claim_ids[claim_index],
                        "state": "complete" if claim_index == 0 else "uploaded",
                        "object_id": object_id,
                        "path": path,
                        "reservation_token": reservation_tokens[2 if claim_index == 0 else 5],
                        "digest": "e" * 64,
                    })

            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                connection.exec_driver_sql(
                    "UPDATE vervfy_storage.cleanup_gate SET enabled=true "
                    "WHERE singleton"
                )

            with worker_engine.connect() as worker:
                with worker.begin():
                    first = worker.execute(sa.text(
                        "SELECT * FROM vervfy_storage.claim_next_cleanup()"
                    )).all()
                with worker.begin():
                    second = worker.execute(sa.text(
                        "SELECT * FROM vervfy_storage.claim_next_cleanup()"
                    )).all()

            self.assertEqual(len(first) + len(second), 1)
            claimed_id = (first or second)[0].object_id
            self.assertEqual(claimed_id, object_ids[4])

            with self.engine.connect() as connection:
                rows = connection.execute(sa.text("""
                    SELECT o.id,j.state,j.error_code,o.state AS object_state
                    FROM vervfy_storage.objects o
                    JOIN vervfy_storage.cleanup_jobs j ON j.object_id=o.id
                    WHERE o.id = ANY(:ids)
                """), {"ids": object_ids}).all()
            by_id = {row.id: row for row in rows}
            self.assertEqual(by_id[object_ids[0]].state, "held")
            self.assertEqual(by_id[object_ids[0]].error_code, "integrity_unverified")
            self.assertEqual(by_id[object_ids[1]].state, "held")
            self.assertEqual(by_id[object_ids[1]].error_code, "integrity_unverified")
            self.assertEqual(by_id[object_ids[2]].state, "held")
            self.assertEqual(by_id[object_ids[2]].error_code, "recording_claimed")
            self.assertEqual(by_id[object_ids[3]].state, "held")
            self.assertEqual(by_id[object_ids[3]].error_code, "recording_claimed")
            self.assertEqual(by_id[object_ids[4]].state, "claimed")
            self.assertEqual(by_id[object_ids[4]].object_state, "deleting")
        finally:
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "SET LOCAL ROLE vervfy_storage_lifecycle_owner"
                )
                connection.exec_driver_sql(
                    "UPDATE vervfy_storage.cleanup_gate SET enabled=false "
                    "WHERE singleton"
                )
                connection.exec_driver_sql("RESET ROLE")
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.cleanup_jobs
                    WHERE object_id=ANY(:ids)
                """), {"ids": object_ids})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a' AND content_id=ANY(:content_ids)
                """), {"content_ids": claim_ids})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.objects WHERE id=ANY(:ids)
                """), {"ids": object_ids})
                connection.execute(sa.text("""
                    DELETE FROM vervfy_storage.namespaces WHERE id=1
                """))
            worker_engine.dispose()
