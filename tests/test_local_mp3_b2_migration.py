"""Disposable PostgreSQL and mock B2 only; no application credentials."""

import hashlib
import io
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import sqlalchemy as sa
import test_staging_migrations as fixtures
from mutagen.id3 import APIC, ID3
from PIL import Image

from b2_storage import B2StorageAdapter, PostgresLedger
from scripts.migrate_local_mp3_to_b2 import (
    load_manifest,
    local_bytes,
    local_embedded_artwork,
    embedded_artwork_is_recoverable,
    open_artwork_journal,
    record_artwork_attempt,
    run_batch,
    verify_runtime_connection,
)


class InputTests(unittest.TestCase):
    def test_embedded_cover_sidecar_keeps_managed_reference_eligible(self):
        image = io.BytesIO()
        Image.new("RGB", (24, 24), "purple").save(image, format="JPEG")
        data = image.getvalue()
        track = {
            "cover_source": "embedded", "cover_path": "preserved/object",
            "cover_url": None, "cover_data": None,
        }
        self.assertTrue(embedded_artwork_is_recoverable(track, data))
        self.assertFalse(embedded_artwork_is_recoverable(
            dict(track, cover_source="user"), data
        ))
        self.assertFalse(embedded_artwork_is_recoverable(
            dict(track, cover_source="unknown"), data
        ))
        self.assertTrue(embedded_artwork_is_recoverable(
            dict(track, cover_data=data), data
        ))
        other = io.BytesIO()
        Image.new("RGB", (24, 24), "orange").save(other, format="JPEG")
        self.assertFalse(embedded_artwork_is_recoverable(
            dict(track, cover_data=other.getvalue()), data
        ))

    def test_runtime_database_role_is_required(self):
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        connection = engine.connect.return_value.__enter__.return_value
        connection.exec_driver_sql.side_effect = [
            Mock(scalar_one=Mock(return_value="app_runtime")),
            Mock(scalar_one=Mock(return_value=1)),
        ]
        verify_runtime_connection(engine)
        connection.exec_driver_sql.side_effect = [
            Mock(scalar_one=Mock(return_value="postgres")),
            Mock(scalar_one=Mock(return_value=1)),
        ]
        with self.assertRaisesRegex(ValueError, "app_runtime"):
            verify_runtime_connection(engine)

    def test_artwork_journal_locks_and_remembers_uncertain_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery-state.json"
            fd, state = open_artwork_journal(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(BlockingIOError):
                open_artwork_journal(path)
            record_artwork_attempt(fd, state, "owner:" + "a" * 64)
            os.close(fd)
            reopened, saved = open_artwork_journal(path)
            try:
                self.assertEqual(saved["attempted"], ["owner:" + "a" * 64])
            finally:
                os.close(reopened)

    def test_local_mp3_artwork_is_extracted_and_normalized(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image_data = io.BytesIO()
            Image.new("RGB", (900, 700), "purple").save(image_data, format="JPEG")
            tags = ID3()
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="cover",
                    data=image_data.getvalue(),
                )
            )
            tags.save(str(root / "cover.mp3"))
            image = local_embedded_artwork(
                root,
                {"file": "cover.mp3"},
            )
            self.assertIsNotNone(image)
            with Image.open(io.BytesIO(image)) as normalized:
                self.assertEqual(normalized.format, "JPEG")
                self.assertLessEqual(max(normalized.size), 600)

    def test_duplicate_and_path_and_hash_guards(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = {
                "owner": "a",
                "track_id": hashlib.sha256(b"audio").hexdigest(),
                "file": "a.mp3",
            }
            (root / "a.mp3").write_bytes(b"audio")
            self.assertEqual(local_bytes(root, row), b"audio")
            self.assertIsNone(local_embedded_artwork(root, row))
            (root / "manifest.json").write_text(json.dumps([row, row]))
            with self.assertRaises(ValueError):
                load_manifest(root / "manifest.json")
            with self.assertRaises(ValueError):
                local_bytes(root, dict(row, track_id="0" * 64))
            (root / "escape.mp3").symlink_to("/etc/passwd")
            with self.assertRaises(ValueError):
                local_bytes(root, dict(row, file="escape.mp3"))
            with self.assertRaises(ValueError):
                local_embedded_artwork(root, dict(row, file="escape.mp3"))


class BatchPostgresTests(unittest.TestCase):
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        with cls.engine.begin() as connection:
            connection.exec_driver_sql("DROP ROLE vervfy_prod_migrator")
            connection.exec_driver_sql(
                "ALTER ROLE migration_owner RENAME TO vervfy_prod_migrator"
            )
            connection.exec_driver_sql(
                "ALTER ROLE vervfy_prod_migrator LOGIN"
            )
        cls.migration_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        with patch.dict(
            "os.environ",
            {
                "DATABASE_URL": cls.migration_url,
                "MIGRATION_DATABASE_URL": cls.migration_url,
            },
        ):
            config = fixtures.Config(str(fixtures.ROOT / "alembic.ini"))
            fixtures.command.upgrade(
                config, "0056_managed_storage_cleanup_gate"
            )
            # Provision 0057 roles and DBA prerequisites only after earlier
            # migrations have finished applying their permission changes.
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
                    GRANT vervfy_b2_deletion_owner TO vervfy_prod_migrator
                        WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
                """)
                connection.exec_driver_sql(
                    "GRANT USAGE ON SCHEMA public TO vervfy_b2_deletion_owner"
                )
                # Model the DBA-only prerequisites required by 0057 in this
                # disposable database; the migration itself still verifies them.
                connection.exec_driver_sql(
                    "GRANT CREATE ON SCHEMA vervfy_storage "
                    "TO vervfy_storage_lifecycle_owner"
                )
                connection.exec_driver_sql(
                    "GRANT DELETE ON vervfy_storage.recording_claims "
                    "TO vervfy_storage_lifecycle_owner"
                )
                connection.exec_driver_sql(
                    "GRANT USAGE ON SCHEMA vervfy_storage "
                    "TO vervfy_prod_migrator"
                )
                connection.exec_driver_sql(
                    "GRANT TRIGGER ON TABLE vervfy_storage.objects "
                    "TO vervfy_prod_migrator"
                )
                lifecycle_prerequisites = connection.exec_driver_sql("""
                    SELECT
                      has_schema_privilege(
                        'vervfy_storage_lifecycle_owner',
                        'vervfy_storage','CREATE'
                      ),
                      has_table_privilege(
                        'vervfy_storage_lifecycle_owner',
                        'vervfy_storage.recording_claims','DELETE'
                      ),
                      has_schema_privilege(
                        'vervfy_prod_migrator','vervfy_storage','USAGE'
                      ),
                      has_table_privilege(
                        'vervfy_prod_migrator',
                        'vervfy_storage.objects','TRIGGER'
                      ),
                      pg_catalog.pg_has_role(
                        'vervfy_prod_migrator',
                        'vervfy_storage_lifecycle_owner','SET'
                      )
                """).one()
                if tuple(lifecycle_prerequisites) != (
                    True, True, True, True, True
                ):
                    raise AssertionError(
                        "Disposable 0057 lifecycle prerequisites differ from "
                        "(CREATE, DELETE, USAGE, TRIGGER, SET): "
                        f"{tuple(lifecycle_prerequisites)!r}"
                    )
            fixtures.command.upgrade(
                config, "0057_b2_account_deletion_outbox"
            )
        app_runtime_url = sa.URL.create(
            "postgresql+psycopg",
            username="app_runtime",
            database="postgres",
            port=fixtures.POSTGRES_TEST_PORT,
            query={"host": str(cls.root)},
        )
        cls.app_engine = sa.create_engine(app_runtime_url)
        cls.addClassCleanup(cls.app_engine.dispose)

    def test_read_only_held_artwork_check_is_tenant_scoped(self):
        with self.engine.begin() as c:
            c.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=true,tenant_limit=1073741824"
            )
        ledger = PostgresLedger(self.app_engine)
        with self.app_engine.begin() as c:
            c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
            self.assertFalse(c.execute(sa.text(
                "SELECT vervfy_b2.has_held_track_artwork('embedded')"
            )).scalar_one())

        held = ledger.reserve_track_artwork("a", "embedded", b"held-test-cover")
        self.assertEqual(held.state, "held")
        with self.engine.connect() as c:
            before = c.exec_driver_sql(
                "SELECT count(*) FROM vervfy_b2.objects"
            ).scalar_one()
            artwork_before = c.exec_driver_sql(
                "SELECT count(*) FROM vervfy_b2.artwork_objects"
            ).scalar_one()
        with self.app_engine.begin() as c:
            c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
            self.assertTrue(c.execute(sa.text(
                "SELECT vervfy_b2.has_held_track_artwork('embedded')"
            )).scalar_one())
        with self.app_engine.begin() as c:
            c.exec_driver_sql("SELECT set_config('app.current_user_id','b',true)")
            self.assertFalse(c.execute(sa.text(
                "SELECT vervfy_b2.has_held_track_artwork('track-b')"
            )).scalar_one())
        with self.assertRaises(sa.exc.DBAPIError):
            with self.app_engine.begin() as c:
                c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
                c.execute(sa.text(
                    "SELECT vervfy_b2.has_held_track_artwork('track-b')"
                )).scalar_one()
        with self.engine.connect() as c:
            self.assertEqual(before, c.exec_driver_sql(
                "SELECT count(*) FROM vervfy_b2.objects"
            ).scalar_one())
            self.assertEqual(artwork_before, c.exec_driver_sql(
                "SELECT count(*) FROM vervfy_b2.artwork_objects"
            ).scalar_one())
            self.assertFalse(c.exec_driver_sql(
                "SELECT has_table_privilege('app_runtime','vervfy_b2.artwork_objects','SELECT')"
            ).scalar_one())
            self.assertFalse(c.exec_driver_sql(
                "SELECT has_table_privilege('app_runtime','vervfy_b2.objects','SELECT')"
            ).scalar_one())
            self.assertTrue(c.exec_driver_sql(
                "SELECT has_function_privilege('app_runtime','vervfy_b2.has_held_track_artwork(text)','EXECUTE')"
            ).scalar_one())
            self.assertFalse(c.exec_driver_sql(
                "SELECT has_function_privilege('app_runtime','vervfy_b2.require_enabled_actor()','EXECUTE')"
            ).scalar_one())

    def test_recovery_dry_run_stops_before_audio_when_cover_is_held(self):
        with tempfile.TemporaryDirectory() as directory:
            data = b"audio-with-a-retained-cover-hold"
            track_id = hashlib.sha256(data).hexdigest()
            row = {"owner": "a", "track_id": track_id, "file": "held.mp3"}
            Path(directory, row["file"]).write_bytes(data)
            with self.engine.begin() as c:
                c.exec_driver_sql(
                    "UPDATE vervfy_b2.policy SET enabled=true,tenant_limit=1073741824"
                )
                c.execute(sa.text("""
                    INSERT INTO vervfy_storage.namespaces
                    VALUES (1,:id,'disposable-test','https://vervfy.invalid','synthetic',false)
                    ON CONFLICT(id) DO NOTHING
                """), {"id": uuid.uuid4()})
                c.execute(sa.text("""
                    INSERT INTO vervfy_storage.objects
                    (id,namespace_id,path,kind,classification,state,tenant_id,
                     reserved_bytes,reservation_token,upload_verified)
                    VALUES (gen_random_uuid(),1,:path,'audio','managed','ready','a',
                            :size,gen_random_uuid(),true)
                """), {"path": "recovery/" + track_id, "size": len(data)})
                c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
                c.execute(sa.text("""
                    INSERT INTO tracks
                    (id,user_id,filename,title,artist,album,duration,has_cover,
                     cover_source,storage_path,size_bytes)
                    VALUES (:track,'a','held.mp3','t','a','l',1,false,'embedded',
                            :path,:size)
                """), {"track": track_id, "path": "recovery/" + track_id,
                       "size": len(data)})
            PostgresLedger(self.app_engine).reserve_track_artwork(
                "a", track_id, b"held-cover-data"
            )
            with self.engine.connect() as c:
                before = c.exec_driver_sql(
                    "SELECT count(*) FROM vervfy_b2.objects"
                ).scalar_one()
            result = run_batch(
                self.app_engine, None, [row], directory, dry_run=True
            )[0]
            self.assertEqual(result["status"], "needs_reconciliation")
            self.assertEqual(result["reason"], "held_artwork_allocation_found")
            self.assertTrue(result["held_artwork_allocation"])
            with self.engine.connect() as c:
                self.assertEqual(before, c.exec_driver_sql(
                    "SELECT count(*) FROM vervfy_b2.objects"
                ).scalar_one())

    def test_batch_preserves_rows_resumes_and_retains_uncertain_allocations(self):
        with tempfile.TemporaryDirectory() as directory:
            rows = []
            for index in range(4):
                data = f"synthetic-original-{index}".encode()
                row = {
                    "owner": "a",
                    "track_id": hashlib.sha256(data).hexdigest(),
                    "file": f"{index}.mp3",
                }
                Path(directory, row["file"]).write_bytes(data)
                rows.append(row)
            with self.engine.begin() as c:
                c.exec_driver_sql("UPDATE vervfy_b2.policy SET enabled=true")
                c.exec_driver_sql(
                    "INSERT INTO vervfy_storage.namespaces VALUES (1,gen_random_uuid(),'disposable-test','https://vervfy.invalid','synthetic',false)"
                )
                c.exec_driver_sql(
                    "INSERT INTO vervfy_storage.objects(id,namespace_id,path,kind,classification,state,tenant_id,reserved_bytes,reservation_token,upload_verified) VALUES (gen_random_uuid(),1,'retained/supabase','audio','managed','ready','a',80,gen_random_uuid(),true)"
                )
                c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
                for row in rows:
                    c.execute(
                        sa.text("""INSERT INTO public.tracks
                        (id,user_id,filename,title,artist,album,duration,has_cover,cover_source,storage_path,size_bytes)
                        VALUES (:track_id,:owner,:file,'t','a','l',1,true,'embedded','retained/supabase',20)"""),
                        row,
                    )
                c.execute(
                    sa.text(
                        "INSERT INTO track_listens(id,user_id,track_id,played_at) VALUES ('migration-listen','a',:track_id,1700000000)"
                    ),
                    rows[0],
                )
                c.execute(
                    sa.text(
                        "INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES ('playlist-a',:track_id,1)"
                    ),
                    rows[0],
                )
                before = self.account_snapshot(c)
                tracks_before = c.exec_driver_sql(
                    "SELECT * FROM tracks ORDER BY user_id,id"
                ).all()
                listens_before = c.exec_driver_sql(
                    "SELECT * FROM track_listens ORDER BY id"
                ).all()
            client = Mock()
            inventory_blocked = {"value": False}
            client.get_bucket_acl.return_value = {
                "ResponseMetadata": {"HTTPStatusCode": 200},
                "Owner": {"ID": "owner"},
                "Grants": [{"Grantee": {"Type": "CanonicalUser", "ID": "owner"}}],
            }
            objects = {}

            def inventory(**kwargs):
                return {
                    "ResponseMetadata": {"HTTPStatusCode": 200},
                    "IsTruncated": inventory_blocked["value"],
                    "Versions": [
                        {"Key": key, "Size": len(data), "VersionId": "v1"}
                        for key, data in objects.items()
                        if key.startswith(kwargs["Prefix"])
                    ],
                }

            client.list_object_versions.side_effect = inventory

            def put(**kwargs):
                objects[kwargs["Key"]] = kwargs["Body"]
                return {"VersionId": "v1", "ResponseMetadata": {"HTTPStatusCode": 200}}

            client.put_object.side_effect = put
            client.get_object.side_effect = lambda **kw: {
                "Body": io.BytesIO(objects[kw["Key"]]),
                "ContentLength": len(objects[kw["Key"]]),
                "VersionId": "v1",
                "ResponseMetadata": {"HTTPStatusCode": 200},
            }
            adapter = B2StorageAdapter(PostgresLedger(self.app_engine), client, None)

            def run(selected, dry=False):
                return [r["status"] for r in run_results(selected, dry)]

            def run_results(selected, dry=False):
                return run_batch(
                    self.app_engine, adapter, selected, directory, dry_run=dry
                )

            # Runtime has the existing function capabilities, but no direct
            # access to private ledger or quota tables.
            with self.app_engine.connect() as c:
                self.assertEqual(
                    c.exec_driver_sql("SELECT current_user").scalar_one(),
                    "app_runtime",
                )
            with self.engine.connect() as c:
                self.assertFalse(
                    c.exec_driver_sql(
                        "SELECT has_table_privilege('app_runtime','vervfy_b2.objects','SELECT')"
                    ).scalar_one()
                )
                self.assertFalse(
                    c.exec_driver_sql(
                        "SELECT has_table_privilege('app_runtime','vervfy_b2.policy','SELECT')"
                    ).scalar_one()
                )

            self.assertEqual(run(rows, True), ["would_migrate"] * 4)
            self.assertFalse(client.mock_calls)
            inventory_blocked["value"] = True
            preflight = run_results(rows[:1])[0]
            self.assertEqual(preflight["status"], "blocked")
            self.assertEqual(preflight["reason"], "storage_preflight_rejected")
            with self.engine.connect() as c:
                self.assertEqual(
                    c.exec_driver_sql(
                        "SELECT count(*) FROM vervfy_b2.objects"
                    ).scalar_one(),
                    0,
                )
            inventory_blocked["value"] = False
            isolated = run_results([dict(rows[0], owner="b")])[0]
            self.assertEqual(isolated["status"], "blocked")
            self.assertEqual(isolated["reason"], "input_or_track_validation_failed")
            with self.engine.begin() as c:
                c.execute(
                    sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                    {"key": "local-b2:a:" + rows[0]["track_id"]},
                )
                self.assertEqual(run(rows[:1]), ["blocked"])
            self.assertEqual(run(rows[:1]), ["migrated"])
            self.assertEqual(run(rows[:1]), ["already_ready"])
            self.assertEqual(client.put_object.call_count, 1)

            # Lost PUT response: retry detects the retained allocation and stops.
            def lost(**kwargs):
                put(**kwargs)
                raise TimeoutError()

            client.put_object.side_effect = lost
            self.assertEqual(run(rows[1:2]), ["blocked"])
            key = next(reversed(objects))
            good = objects[key]
            objects[key] = b"x" * len(good)
            self.assertEqual(run(rows[1:2]), ["needs_reconciliation"])
            objects[key] = good
            # The app_runtime API intentionally does not expose held mapping
            # identifiers, so uncertain allocations require reconciliation.
            self.assertEqual(run(rows[1:2]), ["needs_reconciliation"])
            self.assertEqual(client.put_object.call_count, 2)
            # Crash after reservation, before PUT: never risk a second allocation.
            adapter.ledger.reserve_track(
                "a", rows[2]["track_id"], Path(directory, "2.mp3").read_bytes()
            )
            self.assertEqual(run(rows[2:3]), ["needs_reconciliation"])
            self.assertEqual(client.put_object.call_count, 2)
            with self.engine.begin() as c:
                c.exec_driver_sql("UPDATE vervfy_b2.policy SET tenant_limit=60")
            # Dry-run cannot inspect private quota state; apply's existing
            # reservation function remains the authoritative quota check.
            self.assertEqual(run(rows[3:], True), ["would_migrate"])
            self.assertEqual(run(rows[3:]), ["quota_blocked"])
            with self.engine.connect() as c:
                self.assertEqual(before, self.account_snapshot(c))
                self.assertEqual(
                    tracks_before,
                    c.exec_driver_sql("SELECT * FROM tracks ORDER BY user_id,id").all(),
                )
                self.assertEqual(
                    listens_before,
                    c.exec_driver_sql("SELECT * FROM track_listens ORDER BY id").all(),
                )
                self.assertEqual(
                    c.exec_driver_sql(
                        "SELECT count(*) FROM vervfy_b2.objects"
                    ).scalar_one(),
                    3,
                )
