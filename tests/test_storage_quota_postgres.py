"""Real PostgreSQL checks in the existing fresh disposable-cluster fixture only."""

import concurrent.futures
import threading
import unittest
import uuid

import sqlalchemy as sa
import test_staging_migrations as fixtures
from sqlalchemy.exc import DBAPIError


class StorageQuotaPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.runtime = sa.create_engine(cls.url.set(username="app_runtime"))
        cls.addClassCleanup(cls.runtime.dispose)
        with cls.engine.begin() as c:
            c.execute(
                sa.text("""INSERT INTO vervfy_storage.namespaces VALUES
                (1,:id,'disposable-test','https://vervfy.invalid','synthetic',false)"""),
                {"id": uuid.uuid4()},
            )

    # Used by the shared fixture before/after applying migrations.
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    def setUp(self):
        # This engine is exclusively the new temporary cluster above.
        with self.engine.begin() as c:
            c.exec_driver_sql(
                "TRUNCATE vervfy_storage.cleanup_jobs, vervfy_storage.objects"
            )
            c.exec_driver_sql(
                "UPDATE vervfy_storage.quota_policy SET tenant_limit_bytes=20,total_limit_bytes=30"
            )

    def reserve(self, actor="a", size=15, limit=20, connection=None):
        def run(c):
            c.execute(
                sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                {"actor": actor},
            )
            return c.execute(
                sa.text(
                    "SELECT * FROM vervfy_storage.reserve_sized_object('audio','mp3',:size,:limit)"
                ),
                {"size": size, "limit": limit},
            ).one()

        if connection is not None:
            return run(connection)
        with self.runtime.begin() as c:
            return run(c)

    def test_tenant_ceiling_cannot_be_raised_by_caller_and_global_cap_is_shared(self):
        self.reserve(size=20, limit=999999)
        with self.assertRaises(DBAPIError):
            self.reserve(size=1, limit=999999)
        self.reserve(actor="b", size=10)
        with self.assertRaises(DBAPIError):
            self.reserve(actor="b", size=1)

    def test_retired_failed_and_deleted_objects_remain_charged(self):
        for state in ("retired", "hold", "deleted"):
            with self.subTest(state=state):
                self.setUp()
                obj = self.reserve()
                with self.engine.begin() as c:
                    c.execute(
                        sa.text(
                            "UPDATE vervfy_storage.objects SET state=:state WHERE id=:id"
                        ),
                        {"state": state, "id": obj.object_id},
                    )
                with self.assertRaises(DBAPIError):
                    self.reserve(size=6)

    def test_legacy_unknown_inventory_blocks_admission(self):
        with self.engine.begin() as c:
            c.execute(
                sa.text("""INSERT INTO vervfy_storage.objects
                (id,namespace_id,path,kind,classification,state)
                VALUES (:id,1,'synthetic-legacy','legacy','legacy','hold')"""),
                {"id": uuid.uuid4()},
            )
        with self.assertRaisesRegex(DBAPIError, "reconciliation"):
            self.reserve()

    def test_acl_rls_and_production_cleanup_remain_closed(self):
        obj = self.reserve()
        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','b',true)"))
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT count(*) FROM vervfy_storage.objects"
                ).scalar_one(),
                0,
            )
            self.assertFalse(
                c.exec_driver_sql(
                    "SELECT has_function_privilege(current_user,'vervfy_storage.reserve_object(text,text)','EXECUTE')"
                ).scalar_one()
            )
            self.assertFalse(
                c.exec_driver_sql(
                    "SELECT has_function_privilege(current_user,'vervfy_storage.claim_next_cleanup()','EXECUTE')"
                ).scalar_one()
            )
        for sql in (
            "SELECT * FROM vervfy_storage.reserve_object('audio','mp3')",
            "UPDATE vervfy_storage.quota_policy SET tenant_limit_bytes=99999",
            f"UPDATE vervfy_storage.objects SET reserved_bytes=1 WHERE id='{obj.object_id}'",
        ):
            with self.assertRaises(DBAPIError), self.runtime.begin() as c:
                c.exec_driver_sql(sql)
        with self.engine.connect() as c:
            self.assertFalse(
                c.exec_driver_sql(
                    "SELECT physical_cleanup_enabled FROM vervfy_storage.namespaces"
                ).scalar_one()
            )
            self.assertFalse(
                c.exec_driver_sql(
                    "SELECT has_function_privilege('storage_cleanup_worker','vervfy_storage.claim_next_cleanup()','EXECUTE')"
                ).scalar_one()
            )

    def test_concurrent_admission_only_one_fits(self):
        barrier = threading.Barrier(2)

        def attempt():
            barrier.wait(timeout=5)
            try:
                self.reserve()
                return True
            except DBAPIError:
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        with self.engine.connect() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT sum(reserved_bytes) FROM vervfy_storage.objects"
                ).scalar_one(),
                15,
            )

    def test_concurrent_admission_respects_increased_one_gibibyte_limit(self):
        quota = 1024 * 1024 * 1024
        with self.engine.begin() as c:
            c.execute(
                sa.text(
                    "UPDATE vervfy_storage.quota_policy "
                    "SET tenant_limit_bytes=:quota,total_limit_bytes=:global"
                ),
                {"quota": quota, "global": 2 * quota},
            )
        barrier = threading.Barrier(2)

        def attempt():
            barrier.wait(timeout=5)
            try:
                self.reserve(size=700 * 1024 * 1024, limit=quota)
                return True
            except DBAPIError:
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        with self.engine.connect() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT sum(reserved_bytes) FROM vervfy_storage.objects"
                ).scalar_one(),
                700 * 1024 * 1024,
            )

    def test_rolled_back_reservation_never_charged(self):
        with self.runtime.connect() as c:
            transaction = c.begin()
            self.reserve(connection=c)
            transaction.rollback()
        self.reserve(size=20)

    def test_invalid_size_actor_and_repeatable_read_fail_closed(self):
        for actor, size, limit in (
            ("missing", 1, 20),
            ("a", 0, 20),
            ("a", -1, 20),
            ("a", 1, 0),
        ):
            with self.assertRaises(DBAPIError):
                self.reserve(actor=actor, size=size, limit=limit)
        with (
            self.assertRaises(DBAPIError),
            self.runtime.connect().execution_options(
                isolation_level="REPEATABLE READ"
            ) as c,
        ):
            self.reserve(connection=c)

    def test_track_and_account_deletion_preserve_retained_ledger_and_outbox(self):
        for delete_account in (False, True):
            with (
                self.subTest(delete_account=delete_account),
                self.engine.connect() as c,
            ):
                transaction = c.begin()
                c.exec_driver_sql("SET LOCAL ROLE app_runtime")
                other = self.reserve(actor="b", size=10, connection=c)
                obj = self.reserve(actor="a", size=15, connection=c)
                for state in ("uploading", "ready"):
                    c.execute(
                        sa.text(
                            "SELECT vervfy_storage.advance_upload(:id,:token,:state)"
                        ),
                        {
                            "id": obj.object_id,
                            "token": obj.upload_token,
                            "state": state,
                        },
                    )
                c.execute(
                    sa.text("""INSERT INTO tracks
                    (id,user_id,filename,title,artist,album,duration,has_cover,storage_path)
                    VALUES ('quota-delete-track','a','synthetic.mp3','t','r','l',0,false,:path)"""),
                    {"path": obj.object_path},
                )
                if delete_account:
                    c.exec_driver_sql("DELETE FROM users WHERE id='a'")
                else:
                    c.exec_driver_sql(
                        "DELETE FROM tracks WHERE id='quota-delete-track' AND user_id='a'"
                    )
                    self.assertEqual(
                        c.exec_driver_sql(
                            "SELECT vervfy_storage.retained_bytes()"
                        ).scalar_one(),
                        15,
                    )
                c.exec_driver_sql("RESET ROLE")
                self.assertEqual(
                    c.execute(
                        sa.text(
                            "SELECT reserved_bytes FROM vervfy_storage.objects WHERE id=:id"
                        ),
                        {"id": obj.object_id},
                    ).scalar_one(),
                    15,
                )
                self.assertEqual(
                    c.execute(
                        sa.text(
                            "SELECT requested_by FROM vervfy_storage.cleanup_jobs WHERE object_id=:id"
                        ),
                        {"id": obj.object_id},
                    ).scalar_one(),
                    "a",
                )
                self.assertEqual(
                    c.execute(
                        sa.text(
                            "SELECT tenant_id FROM vervfy_storage.objects WHERE id=:id"
                        ),
                        {"id": other.object_id},
                    ).scalar_one(),
                    "b",
                )
                self.assertEqual(
                    c.exec_driver_sql(
                        "SELECT count(*) FROM users WHERE id='b'"
                    ).scalar_one(),
                    1,
                )
                self.assertFalse(
                    c.exec_driver_sql(
                        "SELECT physical_cleanup_enabled FROM vervfy_storage.namespaces"
                    ).scalar_one()
                )
                transaction.rollback()

    def test_recording_claims_serialize_duplicate_metadata_and_isolate_tenants(self):
        barrier = threading.Barrier(2)
        title = f"recovery-{uuid.uuid4().hex}"

        def claim(index):
            digest = str(index) * 64
            try:
                self.begin_recording(
                    digest,
                    title=title,
                    duration=100 + index,
                )
                return True
            except DBAPIError as exc:
                if exc.orig.sqlstate == "23505":
                    return False
                raise

        def attempt(index):
            barrier.wait(timeout=5)
            return claim(index)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(2))), [False, True])
        # A tenant may upload the same content independently.
        content = uuid.uuid4().hex * 2
        self.assertNotEqual(
            self.begin_recording(content, actor="a").object_id,
            self.begin_recording(content, actor="b").object_id,
        )
        with self.assertRaises(DBAPIError), self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(sa.text("""
                SELECT vervfy_storage.claim_recording(
                    :content,'legacy title','artist',10
                )
            """), {"content": content})
        with self.assertRaises(DBAPIError), self.runtime.begin() as c:
            c.exec_driver_sql("DELETE FROM vervfy_storage.recording_claims")

    def begin_recording(
        self, content, *, actor="a", provider="supabase", title=None, duration=100
    ):
        title = title or f"recovery-{content}"
        with self.runtime.begin() as c:
            c.execute(
                sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                {"actor": actor},
            )
            return c.execute(
                sa.text("""
                    SELECT * FROM vervfy_storage.begin_recording_upload(
                        :content,:title,'recovery artist',:duration,
                        :provider,5,:digest,'audio/mpeg','mp3',20
                    )
                """),
                {
                    "content": content,
                    "title": title,
                    "duration": duration,
                    "provider": provider,
                    "digest": "a" * 64,
                },
            ).one()

    def complete_recording(self, content, reservation, *, actor="a"):
        with self.runtime.begin() as c:
            c.execute(
                sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                {"actor": actor},
            )
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.prepare_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": reservation.lease_token},
            )
        with self.engine.begin() as c:
            c.execute(
                sa.text("""
                    UPDATE vervfy_storage.objects
                       SET state='ready',upload_verified=true WHERE id=:id
                """),
                {"id": reservation.object_id},
            )
        with self.runtime.begin() as c:
            c.execute(
                sa.text("SELECT set_config('app.current_user_id',:actor,true)"),
                {"actor": actor},
            )
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.complete_recording_storage(:content,:lease)
                """),
                {"content": content, "lease": reservation.lease_token},
            )
            c.execute(
                sa.text("""
                    INSERT INTO tracks
                    (id,user_id,filename,title,artist,album,duration,has_cover,storage_path)
                    VALUES (:id,:actor,'recovery.mp3',:title,'recovery artist',
                            'recovery album',100,false,:path)
                """),
                {
                    "id": content,
                    "actor": actor,
                    "title": f"recovery-{content}",
                    "path": reservation.object_path,
                },
            )
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.finalize_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": reservation.lease_token},
            )

    def test_completion_guard_migration_preserves_function_contract_and_grants(self):
        from scripts.production_migration import _check_recording_guard_functions

        signatures = (
            "vervfy_storage.begin_recording_upload(text,text,text,double precision,text,bigint,text,text,text,bigint)",
            "vervfy_storage.release_recording_upload(text,uuid)",
        )
        with self.engine.connect() as c:
            functions = c.execute(
                sa.text("""
                    SELECT requested.signature,
                           pg_catalog.pg_get_userbyid(p.proowner) AS owner,
                           p.prosecdef,p.proconfig,
                           pg_catalog.pg_get_function_result(p.oid) AS result,
                           p.proretset,p.provolatile,language.lanname AS language
                    FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
                    JOIN LATERAL pg_catalog.to_regprocedure(requested.signature) proc
                      ON true
                    JOIN pg_catalog.pg_proc AS p ON p.oid=proc.oid
                    JOIN pg_catalog.pg_language AS language ON language.oid=p.prolang
                """),
                {"signatures": list(signatures)},
            ).all()
            self.assertEqual(len(functions), 2)
            by_signature = {row.signature: row for row in functions}
            for signature, expected_result, returns_set in (
                (
                    signatures[0],
                    "TABLE(object_id uuid, object_path text, reservation_token uuid, "
                    "lease_token uuid, provider_id text)",
                    True,
                ),
                (signatures[1], "void", False),
            ):
                row = by_signature[signature]
                self.assertEqual(row.owner, "vervfy_storage_lifecycle_owner")
                self.assertTrue(row.prosecdef)
                self.assertEqual(
                    [setting.replace(" ", "") for setting in row.proconfig],
                    ["search_path=pg_catalog,pg_temp"],
                )
                self.assertEqual(
                    row.result.replace(" ", ""), expected_result.replace(" ", "")
                )
                self.assertEqual(row.proretset, returns_set)
                self.assertEqual(row.provolatile, "v")
                self.assertEqual(row.language, "plpgsql")

            acl_rows = c.execute(
                sa.text("""
                    SELECT requested.signature,
                           grantee.rolname AS grantee,
                           grantor.rolname AS grantor,
                           acl.privilege_type,acl.is_grantable
                    FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
                    JOIN LATERAL pg_catalog.to_regprocedure(requested.signature) proc
                      ON true
                    JOIN pg_catalog.pg_proc AS p ON p.oid=proc.oid
                    CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) AS acl
                    JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
                    JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
                """),
                {"signatures": list(signatures)},
            ).all()
        expected_acls = {
            (signature, grantee, "vervfy_storage_lifecycle_owner", "EXECUTE", False)
            for signature in signatures
            for grantee in ("vervfy_storage_lifecycle_owner", "app_runtime")
        }
        self.assertEqual({tuple(row) for row in acl_rows}, expected_acls)
        with self.engine.connect() as c:
            c.exec_driver_sql("SET ROLE migration_owner")
            try:
                _check_recording_guard_functions(c)
            finally:
                c.exec_driver_sql("RESET ROLE")

    def test_completed_recording_cannot_be_retried_with_a_new_lease(self):
        content = uuid.uuid4().hex * 2
        reservation = self.begin_recording(content)
        self.complete_recording(content, reservation)

        with self.assertRaises(DBAPIError) as duplicate:
            self.begin_recording(content)
        self.assertEqual(duplicate.exception.orig.sqlstate, "23505")

        with self.engine.connect() as c:
            claim = c.execute(
                sa.text("""
                    SELECT state,lease_token,lease_expires_at
                    FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            ).one()
            self.assertEqual(claim.state, "complete")
            self.assertIsNone(claim.lease_token)
            self.assertIsNone(claim.lease_expires_at)
            self.assertEqual(
                c.execute(
                    sa.text("""
                        SELECT count(*) FROM vervfy_storage.objects
                        WHERE tenant_id='a'
                    """)
                ).scalar_one(),
                1,
            )

    def test_release_after_completion_never_downgrades_the_claim(self):
        content = uuid.uuid4().hex * 2
        reservation = self.begin_recording(content)
        self.complete_recording(content, reservation)

        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.release_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": reservation.lease_token},
            )

        # Exercise a completed row with a matching lease as a defensive race
        # case; the table constraint allows this pair even though normal
        # finalization clears it.
        with self.engine.begin() as c:
            c.execute(
                sa.text("""
                    UPDATE vervfy_storage.recording_claims
                    SET lease_token=:lease,
                        lease_expires_at=clock_timestamp()+interval '1 minute'
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"lease": reservation.lease_token, "content": content},
            )
        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.release_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": reservation.lease_token},
            )

        with self.engine.connect() as c:
            claim = c.execute(
                sa.text("""
                    SELECT state,lease_token
                    FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            ).one()
            self.assertEqual(claim.state, "complete")
            self.assertEqual(claim.lease_token, reservation.lease_token)

    def test_release_with_null_lease_does_not_hold_an_unleased_allocation(self):
        content = uuid.uuid4().hex * 2
        reservation = self.begin_recording(content)
        with self.engine.begin() as c:
            c.execute(
                sa.text("""
                    UPDATE vervfy_storage.recording_claims
                    SET lease_token=NULL,lease_expires_at=NULL
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            )

        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.release_recording_upload(:content,NULL)
                """),
                {"content": content},
            )

        with self.engine.connect() as c:
            claim_state = c.execute(
                sa.text("""
                    SELECT state FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            ).scalar_one()
            object_state = c.execute(
                sa.text("""
                    SELECT state FROM vervfy_storage.objects WHERE id=:id
                """),
                {"id": reservation.object_id},
            ).scalar_one()
        self.assertEqual(claim_state, "reserved")
        self.assertEqual(object_state, "reserved")

    def test_release_requires_current_lease_and_preserves_incomplete_retry(self):
        content = uuid.uuid4().hex * 2
        first = self.begin_recording(content)
        with self.engine.begin() as c:
            c.execute(
                sa.text("""
                    UPDATE vervfy_storage.recording_claims
                    SET lease_expires_at=clock_timestamp()-interval '1 second'
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            )
        retry = self.begin_recording(content)
        self.assertEqual(retry.object_id, first.object_id)
        self.assertNotEqual(retry.lease_token, first.lease_token)

        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            for stale_lease in (first.lease_token, uuid.uuid4()):
                c.execute(
                    sa.text("""
                        SELECT vervfy_storage.release_recording_upload(:content,:lease)
                    """),
                    {"content": content, "lease": stale_lease},
                )
        with self.engine.connect() as c:
            claim = c.execute(
                sa.text("""
                    SELECT state,lease_token
                    FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            ).one()
            self.assertEqual(claim.state, "reserved")
            self.assertEqual(claim.lease_token, retry.lease_token)

        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.release_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": retry.lease_token},
            )
        with self.engine.connect() as c:
            claim = c.execute(
                sa.text("""
                    SELECT state,lease_token
                    FROM vervfy_storage.recording_claims
                    WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            ).one()
            self.assertEqual(claim.state, "reserved")
            self.assertIsNone(claim.lease_token)
            self.assertEqual(
                c.execute(
                    sa.text("""
                        SELECT state FROM vervfy_storage.objects WHERE id=:id
                    """),
                    {"id": retry.object_id},
                ).scalar_one(),
                "hold",
            )
        final_retry = self.begin_recording(content)
        self.assertEqual(final_retry.object_id, first.object_id)
        self.assertNotEqual(final_retry.lease_token, retry.lease_token)

    def test_recording_retry_reuses_one_supabase_allocation_and_fences_concurrency(self):
        content = uuid.uuid4().hex * 2
        first = self.begin_recording(content)

        with self.assertRaises(DBAPIError) as busy:
            self.begin_recording(content)
        self.assertEqual(busy.exception.orig.sqlstate, "55P03")

        with self.engine.begin() as c:
            c.execute(
                sa.text("""
                    UPDATE vervfy_storage.recording_claims
                       SET lease_expires_at=clock_timestamp()-interval '1 second'
                     WHERE tenant_id='a' AND content_id=:content
                """),
                {"content": content},
            )
        crashed_retry = self.begin_recording(content)
        self.assertEqual(crashed_retry.object_id, first.object_id)

        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.prepare_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": crashed_retry.lease_token},
            )
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.release_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": crashed_retry.lease_token},
            )
        retry = self.begin_recording(content)
        self.assertEqual(retry.object_id, first.object_id)
        self.assertEqual(retry.object_path, first.object_path)
        self.assertEqual(retry.reservation_token, first.reservation_token)
        self.assertNotEqual(retry.lease_token, first.lease_token)
        with self.engine.connect() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT count(*) FROM vervfy_storage.objects WHERE tenant_id='a'"
                ).scalar_one(),
                1,
            )
            self.assertEqual(
                c.execute(
                    sa.text("SELECT state FROM vervfy_storage.objects WHERE id=:id"),
                    {"id": first.object_id},
                ).scalar_one(),
                "hold",
            )

    def test_concurrent_recording_attempts_share_one_lease_and_allocation(self):
        content = uuid.uuid4().hex * 2
        barrier = threading.Barrier(2)

        def attempt(_):
            barrier.wait(timeout=5)
            try:
                row = self.begin_recording(content)
                return ("claimed", row.object_id)
            except DBAPIError as exc:
                return ("denied", exc.orig.sqlstate)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertEqual(
            sorted(kind for kind, _ in results),
            ["claimed", "denied"],
        )
        self.assertEqual(
            next(value for kind, value in results if kind == "denied"),
            "55P03",
        )
        with self.engine.connect() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT count(*) FROM vervfy_storage.objects WHERE tenant_id='a'"
                ).scalar_one(),
                1,
            )

    def test_z_b2_recording_retry_reuses_one_private_ledger_allocation(self):
        content = uuid.uuid4().hex * 2
        with self.engine.begin() as c:
            c.exec_driver_sql(
                "UPDATE vervfy_b2.policy SET enabled=true WHERE id=1"
            )
        try:
            first = self.begin_recording(content, provider="b2")
            with self.runtime.begin() as c:
                c.execute(
                    sa.text("SELECT set_config('app.current_user_id','a',true)")
                )
                c.execute(
                    sa.text("""
                        SELECT vervfy_storage.release_recording_upload(:content,:lease)
                    """),
                    {"content": content, "lease": first.lease_token},
                )
            retry = self.begin_recording(content, provider="b2")
            self.assertEqual(retry.object_id, first.object_id)
            self.assertIsNone(retry.object_path)
            self.assertIsNone(retry.reservation_token)
            with self.engine.connect() as c:
                self.assertEqual(
                    c.execute(
                        sa.text("""
                            SELECT count(*) FROM vervfy_b2.objects
                             WHERE id=:id AND owner='a' AND state='held'
                        """),
                        {"id": first.object_id},
                    ).scalar_one(),
                    1,
                )
        finally:
            with self.engine.begin() as c:
                c.exec_driver_sql(
                    "UPDATE vervfy_b2.policy SET enabled=false WHERE id=1"
                )

    def test_supabase_ambiguous_success_is_verified_and_finalized_on_retry(self):
        content = uuid.uuid4().hex * 2
        first = self.begin_recording(content)
        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.prepare_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": first.lease_token},
            )
        # Simulate provider success immediately before the process loses its
        # response; the durable allocation remains the only reusable identity.
        with self.engine.begin() as c:
            c.execute(
                sa.text("""
                    UPDATE vervfy_storage.objects
                       SET state='ready',upload_verified=true WHERE id=:id
                """),
                {"id": first.object_id},
            )
        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.release_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": first.lease_token},
            )
        retry = self.begin_recording(content)
        self.assertEqual(retry.object_id, first.object_id)
        with self.runtime.begin() as c:
            c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.prepare_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": retry.lease_token},
            )
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.complete_recording_storage(:content,:lease)
                """),
                {"content": content, "lease": retry.lease_token},
            )
            c.execute(sa.text("""
                INSERT INTO tracks
                (id,user_id,filename,title,artist,album,duration,has_cover,storage_path)
                VALUES (:id,'a','recovery.mp3',:title,'recovery artist',
                        'recovery album',100,false,:path)
            """), {
                "id": content,
                "title": f"recovery-{content}",
                "path": retry.object_path,
            })
            stored = c.execute(
                sa.text("""
                    SELECT tenant_id,path,state,upload_verified
                      FROM vervfy_storage.objects WHERE id=:id
                """),
                {"id": retry.object_id},
            ).one()
            self.assertEqual(
                tuple(stored),
                ("a", retry.object_path, "live", True),
            )
            c.execute(
                sa.text("""
                    SELECT vervfy_storage.finalize_recording_upload(:content,:lease)
                """),
                {"content": content, "lease": retry.lease_token},
            )
        with self.engine.connect() as c:
            self.assertEqual(
                c.execute(
                    sa.text("""
                        SELECT state FROM vervfy_storage.recording_claims
                         WHERE tenant_id='a' AND content_id=:content
                    """),
                    {"content": content},
                ).scalar_one(),
                "complete",
            )
