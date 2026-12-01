"""Opt-in, low-memory benchmark of the complete guarded 0038→0039 upgrade.

Run only this test node with VERVFY_B2_BENCHMARK_ROWS set. It creates a fresh
disposable PostgreSQL cluster through the migration test fixture.
"""

from __future__ import annotations

import os
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import sqlalchemy as sa
import test_b2_production_migration_runner as migration_fixture
from sqlalchemy import event

from scripts import storage_production_b2_migration as runner
from scripts import storage_production_migration as core


class B2ArtworkLockBenchmarkTests(unittest.TestCase):
    """One synthetic ledger benchmark; keep opt-in and out of normal CI."""

    migration_target = "0038_b2_direct_upload"
    account_snapshot = staticmethod(
        migration_fixture.B2ProductionMigrationPostgresTests.account_snapshot
    )
    _verify_internal_acl_catalog = classmethod(
        migration_fixture.B2ProductionMigrationPostgresTests._verify_internal_acl_catalog.__func__
    )

    @classmethod
    def setUpClass(cls):
        migration_fixture.B2ProductionMigrationPostgresTests.setUpClass.__func__(cls)

    def test_full_guarded_migration_with_synthetic_ledger(self):
        raw_rows = os.environ.get("VERVFY_B2_BENCHMARK_ROWS", "").strip()
        if not raw_rows:
            self.skipTest("Set VERVFY_B2_BENCHMARK_ROWS to opt in")
        rows = int(raw_rows)
        if not 1 <= rows <= 500_000:
            self.fail("Use 1..500000 rows to keep this benchmark memory bounded")

        # One thousand synthetic tenants keep each tenant far below the 150 MiB
        # limit. Disabling only the quota trigger for this bootstrap avoids its
        # intentionally serialized per-row accounting; the runner still checks
        # all normal migration invariants and the policy remains disabled.
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE vervfy_b2.objects DISABLE TRIGGER combined_b2_quota"
            )
            connection.execute(
                sa.text("""
                INSERT INTO vervfy_b2.objects
                    (id,owner,size,digest,state,version,content_type)
                SELECT md5(i::text)::uuid,
                       'bench_' || (i % 1000)::text,
                       1024,repeat('a',64),'ready','synthetic-v1','audio/mpeg'
                FROM generate_series(1,:rows) AS series(i)
            """),
                {"rows": rows},
            )
            connection.exec_driver_sql(
                "ALTER TABLE vervfy_b2.objects ENABLE TRIGGER combined_b2_quota"
            )
            metrics = connection.execute(
                sa.text("""
                SELECT count(*) AS rows,
                       pg_relation_size('vervfy_b2.objects') AS heap_bytes,
                       pg_total_relation_size('vervfy_b2.objects') AS total_bytes
                FROM vervfy_b2.objects
            """)
            ).one()

        expiry = (datetime.now(UTC) + timedelta(minutes=10)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        real_engine_factory = core._engine
        constraint_started = None
        constraint_elapsed = None
        ddl_count = 0

        def measured_engine(target):
            engine = real_engine_factory(target)

            def before_cursor_execute(
                _conn, _cursor, statement, _params, _context, _many
            ):
                nonlocal constraint_started, ddl_count
                if (
                    statement.lstrip()
                    .upper()
                    .startswith("ALTER TABLE VERVFY_B2.OBJECTS")
                ):
                    if ddl_count == 0:
                        constraint_started = time.monotonic()
                    ddl_count += 1

            def after_cursor_execute(
                _conn, _cursor, statement, _params, _context, _many
            ):
                nonlocal constraint_elapsed
                if ddl_count == 2 and statement.lstrip().upper().startswith(
                    "ALTER TABLE VERVFY_B2.OBJECTS"
                ):
                    constraint_elapsed = time.monotonic() - constraint_started

            event.listen(engine, "before_cursor_execute", before_cursor_execute)
            event.listen(engine, "after_cursor_execute", after_cursor_execute)
            return engine

        with (
            patch.object(core, "_verify_client_tls"),
            patch.dict(
                os.environ,
                {"VERVFY_B2_ENABLED": "0", "VERVFY_B2_ACCOUNT_ALLOWLIST": ""},
            ),
            patch.object(core, "_engine", side_effect=measured_engine),
        ):
            started = time.monotonic()
            runner.run_upgrade(self.target, expiry, writers_paused=True)
            elapsed = time.monotonic() - started

        print(
            "0038→0039 guarded migration benchmark: "
            f"rows={metrics.rows} heap_bytes={metrics.heap_bytes} "
            f"total_bytes={metrics.total_bytes} "
            f"constraint_pair_seconds={constraint_elapsed:.3f} "
            f"guarded_upgrade_seconds={elapsed:.3f}"
        )
