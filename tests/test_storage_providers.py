"""Provider dispatch and real, disposable PostgreSQL admission regressions."""

import asyncio
import concurrent.futures
import dataclasses
import hashlib
import io
import threading
import unittest
import uuid
from contextlib import asynccontextmanager
from unittest.mock import Mock, patch

import httpx
import sqlalchemy as sa
import test_staging_migrations as fixtures
from alembic.config import Config
from sqlalchemy.exc import DBAPIError

import audio_store
from alembic import command
from storage_namespace import NamespaceBinding
from storage_providers import ProviderId, get_provider


class ProviderInterfaceTests(unittest.TestCase):
    def test_default_is_supabase_and_alternatives_fail_closed(self):
        self.assertEqual(get_provider().provider_id, ProviderId.SUPABASE)
        for name in ("b2", "tigris", "filesystem", "", None):
            with self.subTest(name=name), self.assertRaises(audio_store.StorageError):
                get_provider(name)
        self.assertFalse(hasattr(get_provider(), "delete"))
        self.assertFalse(hasattr(get_provider(), "delete_if_present"))

    def test_binding_and_provider_ids_are_immutable(self):
        binding = NamespaceBinding(
            uuid.uuid4(), "test", "https://vervfy.invalid", "synthetic"
        )
        self.assertEqual(binding.provider_id, "supabase")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            binding.provider_id = "b2"
        with self.assertRaises(AttributeError):
            get_provider().provider_id = "b2"

    def test_verified_upload_keeps_existing_bounded_implementation(self):
        import storage_lifecycle as lifecycle

        binding = NamespaceBinding(
            uuid.uuid4(), "test", "https://vervfy.invalid", "synthetic"
        )
        with (
            patch.object(lifecycle, "_run", side_effect=lambda factory: factory()),
            patch.object(lifecycle, "_transfer", new=Mock(return_value="verified")) as transfer,
        ):
            get_provider().upload_verified(
                binding, "path", "source", "audio/mpeg", 4, b"hash"
            )
        transfer.assert_called_once_with(
            binding, "path", "source", "audio/mpeg", 4, b"hash"
        )

    def test_failed_upload_is_held_without_refund_or_delete(self):
        import tempfile

        import storage_lifecycle as lifecycle

        binding = NamespaceBinding(
            uuid.uuid4(), "test", "https://vervfy.invalid", "synthetic"
        )
        reservation = lifecycle.Reservation(
            uuid.uuid4(), "synthetic-path", uuid.uuid4()
        )
        with tempfile.NamedTemporaryFile() as source:
            source.write(b"synthetic")
            source.flush()
            with (
                patch.object(lifecycle, "local_storage_selected", return_value=False),
                patch.object(lifecycle, "require_storage_writes_enabled"),
                patch.object(
                    lifecycle, "_reuse_abandoned_reservation", return_value=None
                ),
                patch.object(
                    lifecycle, "_reserve", return_value=reservation
                ) as reserve,
                patch.object(lifecycle, "_advance") as advance,
                patch.object(lifecycle, "_binding", return_value=binding),
                patch.object(lifecycle, "get_provider") as provider,
            ):
                provider.return_value.upload_verified.side_effect = (
                    audio_store.StorageError("Unconfirmed upload")
                )
                with self.assertRaises(audio_store.StorageError):
                    lifecycle.upload_file(
                        "a", "audio", source.name, "audio/mpeg", "mp3"
                    )
            reserve.assert_called_once_with("a", "audio", "mp3", 9, hashlib.sha256(b"synthetic").digest())
            self.assertEqual(
                [call.args[2] for call in advance.call_args_list], ["uploading", "hold"]
            )
            provider.return_value.delete.assert_not_called()

    def test_supabase_retries_verify_before_post_and_recover_ambiguous_success(self):
        import storage_lifecycle as lifecycle

        binding = NamespaceBinding(
            uuid.uuid4(), "test", "https://vervfy.invalid", "synthetic"
        )
        for scenario in ("existing", "ambiguous", "rejected"):
            with self.subTest(scenario=scenario):
                state = {"present": scenario == "existing"}
                calls = []
                client_holder = {}

                async def provider(
                    request, scenario=scenario, calls=calls, state=state
                ):
                    calls.append(request.method)
                    if request.method == "GET":
                        return httpx.Response(
                            200 if state["present"] else 404,
                            content=b"synthetic" if state["present"] else b"",
                            headers={"content-encoding": "identity"},
                        )
                    self.assertEqual(await request.aread(), b"synthetic")
                    if scenario == "ambiguous":
                        state["present"] = True
                    return httpx.Response(
                        500 if scenario != "existing" else 201
                    )

                @asynccontextmanager
                async def network(
                    _binding,
                    *,
                    verification_only=False,
                    client_holder=client_holder,
                ):
                    del _binding, verification_only
                    yield client_holder["client"]

                async def run(client_holder=client_holder):
                    async with httpx.AsyncClient(
                        base_url=binding.endpoint,
                        transport=httpx.MockTransport(provider),
                    ) as client:
                        client_holder["client"] = client
                        with patch.object(lifecycle, "_network", network):
                            await lifecycle._transfer(
                                binding,
                                "v2/path",
                                io.BytesIO(b"synthetic"),
                                "audio/mpeg",
                                9,
                                hashlib.sha256(b"synthetic").digest(),
                            )

                if scenario == "rejected":
                    with self.assertRaises(audio_store.StorageError):
                        asyncio.run(run())
                    self.assertEqual(
                        calls,
                        (["GET", "POST", "GET"] * lifecycle.TRANSFER_MAX_ATTEMPTS)
                        + ["GET"],
                    )
                elif scenario == "existing":
                    asyncio.run(run())
                    self.assertEqual(calls, ["GET"])
                else:
                    asyncio.run(run())
                    self.assertEqual(calls, ["GET", "POST", "GET"])

    def test_recording_allocation_is_fenced_and_released_after_provider_failure(self):
        import tempfile

        import storage_lifecycle as lifecycle

        binding = NamespaceBinding(
            uuid.uuid4(), "test", "https://vervfy.invalid", "synthetic"
        )
        with tempfile.NamedTemporaryFile() as source:
            source.write(b"synthetic")
            source.flush()
            reservation = lifecycle.RecordingReservation(
                uuid.uuid4(),
                "v2/user/audio/recording.mp3",
                uuid.uuid4(),
                uuid.uuid4(),
                "supabase",
                9,
                hashlib.sha256(b"synthetic").hexdigest(),
                "audio/mpeg",
            )
            for failed in (False, True):
                with (
                    self.subTest(failed=failed),
                    patch.object(lifecycle, "local_storage_selected", return_value=False),
                    patch.object(lifecycle, "_prepare_recording_storage") as prepare,
                    patch.object(lifecycle, "_binding", return_value=binding),
                    patch.object(lifecycle, "get_provider") as get_provider,
                    patch.object(lifecycle, "_complete_recording_storage") as complete,
                    patch.object(lifecycle, "_recording_transition") as transition,
                ):
                    upload = get_provider.return_value.upload_verified
                    if failed:
                        upload.side_effect = audio_store.StorageError(
                            "provider unavailable"
                        )
                        with self.assertRaises(audio_store.StorageError):
                            lifecycle.upload_recording_file(
                                "a", "recording", reservation, source.name
                            )
                        transition.assert_called_once_with(
                            "a",
                            "recording",
                            reservation.lease_token,
                            "release_recording_upload",
                        )
                    else:
                        self.assertEqual(
                            lifecycle.upload_recording_file(
                                "a", "recording", reservation, source.name
                            ),
                            reservation.path,
                        )
                        complete.assert_called_once_with(
                            "a", "recording", reservation.lease_token
                        )
                        transition.assert_not_called()
                    self.assertEqual(
                        prepare.call_args_list,
                        [
                            unittest.mock.call(
                                "a", "recording", reservation.lease_token
                            )
                        ]
                        if not failed
                        else [
                            unittest.mock.call(
                                "a", "recording", reservation.lease_token
                            ),
                            unittest.mock.call(
                                "a", "recording", reservation.lease_token
                            ),
                        ],
                    )


class ProviderQuotaPostgresTests(unittest.TestCase):
    migration_target = "0034_storage_byte_reservations"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.runtime = sa.create_engine(cls.url.set(username="app_runtime"))
        cls.addClassCleanup(cls.runtime.dispose)
        cls.namespace = uuid.uuid4()
        with cls.engine.begin() as c:
            c.execute(
                sa.text("""INSERT INTO vervfy_storage.namespaces
                VALUES (1,:id,'disposable-test','https://vervfy.invalid','synthetic',false)"""),
                {"id": cls.namespace},
            )
            c.exec_driver_sql("SET LOCAL ROLE app_runtime")
            c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
            cls.legacy = c.exec_driver_sql(
                "SELECT * FROM vervfy_storage.reserve_sized_object('audio','mp3',5,100)"
            ).one()
        with cls.engine.connect() as c:
            cls.before_namespace = c.exec_driver_sql(
                "SELECT * FROM vervfy_storage.namespaces"
            ).one()
            cls.before_object = c.exec_driver_sql(
                "SELECT * FROM vervfy_storage.objects"
            ).one()
            cls.before_accounts = cls.account_snapshot(c)
        # Apply the existing storage migrations under the staging migration
        # owner first. Revision 0057 has a separate, production-shaped login and
        # role graph, so provision that boundary before applying only 0057.
        with patch.dict(
            "os.environ",
            {
                "DATABASE_URL": cls.migration_url,
                "MIGRATION_DATABASE_URL": cls.migration_url,
            },
        ):
            command.upgrade(
                Config(str(fixtures.ROOT / "alembic.ini")),
                "0056_managed_storage_cleanup_gate",
            )

        with cls.engine.connect() as c:
            version_schemas = c.exec_driver_sql("""
                SELECT n.nspname
                FROM pg_catalog.pg_class AS r
                JOIN pg_catalog.pg_namespace AS n ON n.oid=r.relnamespace
                WHERE r.relname='alembic_version' AND r.relkind='r'
                ORDER BY n.nspname
            """).scalars().all()
            version_rows = {}
            for schema_name in version_schemas:
                quoted_schema = schema_name.replace('"', '""')
                version_rows[schema_name] = c.exec_driver_sql(
                    f'SELECT version_num FROM "{quoted_schema}".alembic_version'
                ).scalars().all()
            if version_rows.get("public") != ["0056_managed_storage_cleanup_gate"]:
                raise AssertionError(
                    f"Unexpected Alembic revision table state after 0056 upgrade: {version_rows!r}"
                )

        with cls.engine.begin() as c:
            c.exec_driver_sql(
                "ALTER TABLE public.alembic_version NO FORCE ROW LEVEL SECURITY"
            )
            c.exec_driver_sql(
                "ALTER TABLE public.alembic_version DISABLE ROW LEVEL SECURITY"
            )
            c.exec_driver_sql("""
                CREATE ROLE vervfy_b2_deletion_owner NOLOGIN NOINHERIT
                    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
            """)
            c.exec_driver_sql("""
                CREATE ROLE b2_deletion_worker LOGIN NOINHERIT
                    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
            """)
            c.exec_driver_sql("""
                ALTER ROLE vervfy_prod_migrator LOGIN NOINHERIT
                    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
            """)
            c.exec_driver_sql(
                "ALTER ROLE vervfy_prod_migrator IN DATABASE postgres SET search_path TO public"
            )
            c.exec_driver_sql("""
                GRANT vervfy_b2_deletion_owner TO vervfy_prod_migrator
                    WITH ADMIN FALSE, INHERIT FALSE, SET TRUE
            """)
            c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO vervfy_prod_migrator"
            )
            c.exec_driver_sql(
                "GRANT USAGE ON SCHEMA public TO vervfy_b2_deletion_owner"
            )
            c.exec_driver_sql(
                "ALTER SCHEMA vervfy_b2 OWNER TO vervfy_prod_migrator"
            )
            for table in (
                "public.alembic_version",
                "public.users",
                "vervfy_b2.objects",
                "vervfy_b2.track_objects",
                "vervfy_b2.artwork_objects",
            ):
                c.exec_driver_sql(
                    f"ALTER TABLE {table} OWNER TO vervfy_prod_migrator"
                )

        cls.deletion_migrator_url = cls.url.set(
            username="vervfy_prod_migrator"
        ).render_as_string(hide_password=False)
        with cls.engine.connect() as superuser_probe:
            superuser_state = superuser_probe.exec_driver_sql("""
                SELECT current_database(),
                       (SELECT array_agg(version_num) FROM public.alembic_version),
                       pg_catalog.pg_get_userbyid(c.relowner),
                       c.relrowsecurity,c.relforcerowsecurity
                FROM pg_catalog.pg_class AS c
                WHERE c.oid='public.alembic_version'::regclass
            """).one()
        probe_engine = sa.create_engine(cls.deletion_migrator_url)
        cls.addClassCleanup(probe_engine.dispose)
        with probe_engine.connect() as probe:
            migration_identity = probe.exec_driver_sql("""
                SELECT current_database(),session_user,current_user,
                       current_setting('search_path'),
                       has_schema_privilege(current_user,'public','USAGE'),
                       has_table_privilege(current_user,'public.alembic_version','SELECT'),
                       pg_catalog.pg_get_userbyid(c.relowner),
                       c.relrowsecurity,c.relforcerowsecurity,
                       to_regclass('public.alembic_version')::text,
                       (SELECT array_agg(version_num) FROM public.alembic_version)
                FROM pg_catalog.pg_class AS c
                WHERE c.oid='public.alembic_version'::regclass
            """).one()
        if tuple(migration_identity)[1:] != (
            "vervfy_prod_migrator", "vervfy_prod_migrator", "public", True, True,
            "vervfy_prod_migrator", False, False, "alembic_version",
            ["0056_managed_storage_cleanup_gate"],
        ):
            raise AssertionError(
                "0057 migration login does not see the expected 0056 state; "
                f"superuser={superuser_state!r}, migrator={migration_identity!r}"
            )
        with patch.dict(
            "os.environ",
            {
                "DATABASE_URL": cls.deletion_migrator_url,
                "MIGRATION_DATABASE_URL": cls.deletion_migrator_url,
            },
        ):
            command.upgrade(
                Config(str(fixtures.ROOT / "alembic.ini")),
                "0057_b2_account_deletion_outbox",
            )

    def setUp(self):
        self.c = self.engine.connect()
        self.addCleanup(self.c.close)
        self.tx = self.c.begin()
        self.addCleanup(self.tx.rollback)

    def actor(self, actor="a"):
        self.c.exec_driver_sql("SET LOCAL ROLE app_runtime")
        self.c.execute(
            sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
            {"actor": actor},
        )

    def denied(self, sql):
        with self.assertRaises(DBAPIError), self.c.begin_nested():
            self.c.exec_driver_sql(sql)

    def test_upgrade_preserves_bindings_objects_accounts_and_cleanup_barriers(self):
        self.assertEqual(
            tuple(
                self.c.exec_driver_sql("SELECT * FROM vervfy_storage.namespaces").one()
            )[:-1],
            tuple(self.before_namespace),
        )
        obj = self.c.exec_driver_sql("SELECT * FROM vervfy_storage.objects").one()
        # Later migrations append provider/inventory metadata columns. Compare
        # the original allocation columns without treating those additions as
        # a mutation of the pre-existing object.
        self.assertEqual(
            tuple(obj)[: len(self.before_object)], tuple(self.before_object)
        )
        self.assertEqual(obj.provider_id, "supabase")
        self.assertEqual(self.account_snapshot(self.c), self.before_accounts)
        self.assertFalse(
            self.c.exec_driver_sql(
                "SELECT physical_cleanup_enabled FROM vervfy_storage.namespaces"
            ).scalar_one()
        )
        self.assertTrue(
            self.c.exec_driver_sql(
                "SELECT has_function_privilege('storage_cleanup_worker','vervfy_storage.claim_next_cleanup()','EXECUTE')"
            ).scalar_one()
        )
        self.assertFalse(
            self.c.exec_driver_sql(
                "SELECT has_function_privilege('app_runtime','vervfy_storage.claim_next_cleanup()','EXECUTE')"
            ).scalar_one()
        )
        self.assertFalse(
            self.c.exec_driver_sql(
                "SELECT has_function_privilege('vervfy_storage_cleanup','vervfy_storage.claim_next_cleanup()','EXECUTE')"
            ).scalar_one()
        )
        with self.c.begin_nested():
            self.c.exec_driver_sql("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
            self.assertFalse(
                self.c.exec_driver_sql(
                    "SELECT vervfy_storage.cleanup_gate_is_open()"
                ).scalar_one()
            )
            self.c.exec_driver_sql("RESET ROLE")
        self.denied("UPDATE vervfy_storage.namespaces SET provider_id='supabase'")
        self.denied("UPDATE vervfy_storage.objects SET provider_id='b2'")

    def test_provider_cap_applies_to_old_and_new_entry_points_without_refunds(self):
        self.c.exec_driver_sql(
            "UPDATE vervfy_storage.provider_quota_policy SET limit_bytes=10"
        )
        self.actor()
        self.c.exec_driver_sql(
            "SELECT * FROM vervfy_storage.reserve_provider_object('supabase','audio','mp3',5,100)"
        )
        self.denied(
            "SELECT * FROM vervfy_storage.reserve_sized_object('audio','mp3',1,100)"
        )
        self.denied(
            "SELECT * FROM vervfy_storage._reserve_sized_global('audio','mp3',1,100)"
        )
        self.c.exec_driver_sql("RESET ROLE")
        self.c.exec_driver_sql("UPDATE vervfy_storage.objects SET state='hold'")
        self.actor("b")
        self.denied(
            "SELECT * FROM vervfy_storage.reserve_provider_object('supabase','audio','mp3',1,100)"
        )
        self.assertEqual(
            self.c.exec_driver_sql(
                "SELECT count(*) FROM vervfy_storage.objects"
            ).scalar_one(),
            0,
        )

    def test_disabled_providers_and_runtime_policy_edits_are_denied(self):
        self.actor()
        for provider in ("b2", "tigris"):
            self.denied(
                f"SELECT * FROM vervfy_storage.reserve_provider_object('{provider}','audio','mp3',1,100)"
            )
        self.denied(
            "UPDATE vervfy_storage.provider_quota_policy SET limit_bytes=999999"
        )
        self.denied("SELECT * FROM vervfy_storage.provider_quota_policy")
        self.denied(
            "SELECT * FROM vervfy_storage.reserve_provider_object(NULL,'audio','mp3',1,100)"
        )

    def test_unknown_inventory_still_blocks_and_rollback_is_not_charged(self):
        with self.c.begin_nested() as savepoint:
            self.actor()
            self.c.exec_driver_sql(
                "SELECT * FROM vervfy_storage.reserve_provider_object('supabase','audio','mp3',7,100)"
            )
            savepoint.rollback()
        self.assertEqual(
            self.c.exec_driver_sql(
                "SELECT sum(reserved_bytes) FROM vervfy_storage.objects"
            ).scalar_one(),
            5,
        )
        self.c.exec_driver_sql("UPDATE vervfy_storage.objects SET reserved_bytes=NULL")
        self.actor()
        self.denied(
            "SELECT * FROM vervfy_storage.reserve_provider_object('supabase','audio','mp3',1,100)"
        )

    def test_concurrent_tenants_share_one_atomic_provider_ceiling(self):
        # Separate committed policy update is restored even if an assertion fails.
        with self.engine.begin() as c:
            old_cap = c.exec_driver_sql(
                "SELECT limit_bytes FROM vervfy_storage.provider_quota_policy"
            ).scalar_one()
            c.exec_driver_sql(
                "UPDATE vervfy_storage.provider_quota_policy SET limit_bytes=15"
            )
        barrier = threading.Barrier(2)

        def reserve(actor):
            barrier.wait(timeout=5)
            try:
                with self.runtime.begin() as c:
                    c.execute(
                        sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                        {"actor": actor},
                    )
                    c.exec_driver_sql(
                        "SELECT * FROM vervfy_storage.reserve_provider_object('supabase','audio','mp3',10,100)"
                    )
                return True
            except DBAPIError as exc:
                if exc.orig.sqlstate != "54000":
                    raise
                return False

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, ("a", "b")))
            self.assertEqual(sorted(results), [False, True])
            with self.engine.connect() as c:
                self.assertEqual(
                    c.exec_driver_sql(
                        "SELECT sum(reserved_bytes) FROM vervfy_storage.objects"
                    ).scalar_one(),
                    15,
                )
        finally:
            with self.engine.begin() as c:
                # This cluster contains only synthetic, unreferenced reservations.
                c.execute(
                    sa.text("DELETE FROM vervfy_storage.objects WHERE id<>:id"),
                    {"id": self.legacy.object_id},
                )
                c.execute(
                    sa.text(
                        "UPDATE vervfy_storage.provider_quota_policy SET limit_bytes=:cap"
                    ),
                    {"cap": old_cap},
                )
