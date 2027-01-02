import io
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

from migration_snapshot import copy_migration_snapshot
from sqlalchemy.engine import URL

from scripts import production_migration as production_runner
from scripts.production_migration import (
    AUTHORIZATION_TTL,
    AUTHORIZATIONS,
    ACCOUNT_DELETION_START_REVISION,
    ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
    ACCOUNT_DELETION_PERMISSIONS_START_REVISION,
    ACCOUNT_DELETION_TARGET_REVISION,
    FOLLOWUP_START_REVISION,
    FOLLOWUP_TARGET_REVISION,
    PRODUCTION_PROJECT_REF,
    REQUIRED_TABLES,
    START_REVISION,
    TARGET_REVISION,
    UPLOAD_ACCESS_START_REVISION,
    UPLOAD_ACCESS_TARGET_REVISION,
    UPLOAD_QUEUE_START_REVISION,
    UPLOAD_QUEUE_TARGET_REVISION,
    UPLOAD_RECOVERY_START_REVISION,
    UPLOAD_RECOVERY_TARGET_REVISION,
    UPLOAD_WORKER_ACCESS_START_REVISION,
    UPLOAD_WORKER_ACCESS_TARGET_REVISION,
    MigrationBlocked,
    ProductionTarget,
    load_target,
    preflight,
    validate_authorization,
    validate_migration_chain,
)


def validate_against_latest_supported_history(target_revision):
    with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
        root = Path(directory)
        copy_migration_snapshot(
            production_runner.ROOT,
            root,
            production_runner.ACCOUNT_DELETION_AUDIT_TARGET_REVISION,
        )
        with patch.object(production_runner, "ROOT", root):
            validate_migration_chain(target_revision)


class ProductionTargetTests(unittest.TestCase):
    def setUp(self):
        self.ca_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.ca_dir.cleanup)
        self.ca = Path(self.ca_dir.name) / "ca.pem"
        self.ca.write_text("test CA bundle\n")
        self.env = {
            "VERVFY_ENVIRONMENT": "production",
            "VERVFY_PRODUCTION_PROJECT_REF": PRODUCTION_PROJECT_REF,
            "VERVFY_PRODUCTION_EXPECTED_DATABASE": "postgres",
            "VERVFY_PRODUCTION_EXPECTED_USER": "vervfy_prod_migrator",
            "VERVFY_PRODUCTION_CA_FILE": str(self.ca),
            "PGSSLROOTCERT": str(self.ca.resolve()),
            "VERVFY_PRODUCTION_DATABASE_URL": URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
                query={
                    "sslmode": "verify-full",
                    "sslrootcert": str(self.ca.resolve()),
                },
            ).render_as_string(hide_password=False),
        }

    def test_accepts_exact_direct_production_target_with_verify_full(self):
        target = load_target(self.env)
        self.assertEqual(target.project_ref, self.env["VERVFY_PRODUCTION_PROJECT_REF"])
        self.assertEqual(target.url.host, f"db.{PRODUCTION_PROJECT_REF}.supabase.co")
        self.assertEqual(target.url.query["sslmode"], "verify-full")
        self.assertEqual(target.connection_mode, "direct")

    def test_accepts_exact_project_session_pooler_username(self):
        self.env["VERVFY_PRODUCTION_CONNECTION_MODE"] = "session"
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = URL.create(
            "postgresql+psycopg",
            username=f"vervfy_prod_migrator.{PRODUCTION_PROJECT_REF}",
            password="placeholder-secret",
            host="aws-0-us-east-2.pooler.supabase.com",
            port=5432,
            database="postgres",
            query={
                "sslmode": "verify-full",
                "sslrootcert": str(self.ca.resolve()),
            },
        ).render_as_string(hide_password=False)

        target = load_target(self.env)
        self.assertEqual(target.connection_mode, "session")
        self.assertEqual(
            target.url.username,
            f"vervfy_prod_migrator.{PRODUCTION_PROJECT_REF}",
        )
        self.assertEqual(target.username, "vervfy_prod_migrator")

    def test_upgrade_rejects_session_pooler_instead_of_direct_login(self):
        self.env["VERVFY_PRODUCTION_CONNECTION_MODE"] = "session"
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = URL.create(
            "postgresql+psycopg",
            username=f"vervfy_prod_migrator.{PRODUCTION_PROJECT_REF}",
            password="placeholder-secret",
            host="aws-0-us-east-2.pooler.supabase.com",
            port=5432,
            database="postgres",
            query={
                "sslmode": "verify-full",
                "sslrootcert": str(self.ca.resolve()),
            },
        ).render_as_string(hide_password=False)
        target = load_target(self.env)

        with patch.object(production_runner, "_engine") as engine, self.assertRaisesRegex(
            MigrationBlocked, "direct vervfy_prod_migrator"
        ):
            production_runner.run_upgrade(target, "2099-01-01T00:00:00Z")
        engine.assert_not_called()

    def test_rejects_staging_project_even_if_url_matches(self):
        self.env["VERVFY_PRODUCTION_PROJECT_REF"] = "xgqvwqogdtktgfuubzwk"
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = self.env[
            "VERVFY_PRODUCTION_DATABASE_URL"
        ].replace(
            f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
            "db.xgqvwqogdtktgfuubzwk.supabase.co",
        )
        with self.assertRaisesRegex(MigrationBlocked, "project reference"):
            load_target(self.env)

    def test_rejects_host_or_role_mismatch(self):
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = self.env[
            "VERVFY_PRODUCTION_DATABASE_URL"
        ].replace("vervfy_prod_migrator", "app_runtime")
        with self.assertRaisesRegex(MigrationBlocked, "must match"):
            load_target(self.env)

    def test_rejects_session_pooler_identity_mode_and_endpoint_mismatches(self):
        valid_url = URL.create(
            "postgresql+psycopg",
            username=f"vervfy_prod_migrator.{PRODUCTION_PROJECT_REF}",
            password="placeholder-secret",
            host="aws-0-us-east-2.pooler.supabase.com",
            port=5432,
            database="postgres",
            query={
                "sslmode": "verify-full",
                "sslrootcert": str(self.ca.resolve()),
            },
        )
        self.env["VERVFY_PRODUCTION_CONNECTION_MODE"] = "session"
        cases = (
            ("unqualified login", valid_url.set(username="vervfy_prod_migrator")),
            (
                "wrong project-qualified login",
                valid_url.set(username="vervfy_prod_migrator.otherprojectref"),
            ),
            ("wrong project ref", None),
            (
                "wrong pooler host",
                valid_url.set(host="aws-0-us-west-1.pooler.supabase.com"),
            ),
            ("transaction-pooling port", valid_url.set(port=6543)),
            ("wrong database", valid_url.set(database="other")),
            (
                "unverified TLS",
                valid_url.set(
                    query={"sslmode": "require", "sslrootcert": str(self.ca)}
                ),
            ),
        )
        for label, url in cases:
            with self.subTest(label=label):
                if label == "wrong project ref":
                    env = {
                        **self.env,
                        "VERVFY_PRODUCTION_PROJECT_REF": "abcdefghijklmnopqrst",
                    }
                else:
                    env = {
                        **self.env,
                        "VERVFY_PRODUCTION_DATABASE_URL": url.render_as_string(
                            hide_password=False
                        ),
                    }
                with self.assertRaises(MigrationBlocked):
                    load_target(env)

    def test_pooler_requires_explicit_session_mode(self):
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = URL.create(
            "postgresql+psycopg",
            username=f"vervfy_prod_migrator.{PRODUCTION_PROJECT_REF}",
            password="placeholder-secret",
            host="aws-0-us-east-2.pooler.supabase.com",
            port=5432,
            database="postgres",
            query={
                "sslmode": "verify-full",
                "sslrootcert": str(self.ca.resolve()),
            },
        ).render_as_string(hide_password=False)
        with self.assertRaisesRegex(MigrationBlocked, "direct host"):
            load_target(self.env)

    def test_rejects_unapproved_role_and_connection_mode(self):
        for name, value in (
            ("VERVFY_PRODUCTION_EXPECTED_USER", "postgres"),
            ("VERVFY_PRODUCTION_CONNECTION_MODE", "transaction"),
        ):
            with self.subTest(name=name), self.assertRaises(MigrationBlocked):
                load_target({**self.env, name: value})

    def test_rejects_non_verifying_tls(self):
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = self.env[
            "VERVFY_PRODUCTION_DATABASE_URL"
        ].replace("verify-full", "require")
        with self.assertRaisesRegex(MigrationBlocked, "sslmode=verify-full"):
            load_target(self.env)

    def test_rejects_database_url_fallback_and_libpq_overrides(self):
        for name in ("DATABASE_URL", "PGHOST", "PGSSLMODE"):
            with self.subTest(name=name), self.assertRaises(MigrationBlocked):
                load_target({**self.env, name: "unexpected"})

    def test_requires_pgsslrootcert(self):
        env = {**self.env}
        del env["PGSSLROOTCERT"]
        with self.assertRaisesRegex(MigrationBlocked, "PGSSLROOTCERT"):
            load_target(env)

    def test_rejects_invalid_pgsslrootcert_paths(self):
        cases = (
            ("relative", "ca.pem"),
            ("nonexistent", str(self.ca / "missing.pem")),
        )
        for label, path in cases:
            with self.subTest(label=label), self.assertRaisesRegex(
                MigrationBlocked, "PGSSLROOTCERT"
            ):
                load_target({**self.env, "PGSSLROOTCERT": path})

        with patch.object(
            production_runner.os, "access", return_value=False
        ), self.assertRaisesRegex(MigrationBlocked, "PGSSLROOTCERT"):
            load_target(self.env)


class UploadWorkerPrivilegeCheckTests(unittest.TestCase):
    def _connection(
        self, *, worker_execute=True, runtime_execute=True, direct=(False, False)
    ):
        connection = MagicMock()
        expected_direct = ["app_runtime:EXECUTE:false"]
        expected_roles = [
            "app_runtime",
            "vervfy_storage_lifecycle_owner",
        ]
        if worker_execute:
            expected_direct.append("storage_cleanup_worker:EXECUTE:false")
            expected_roles.append("storage_cleanup_worker")
        functions = [
            {
                "owner": "vervfy_storage_lifecycle_owner",
                "security_definer": True,
                "proconfig": ["search_path=pg_catalog, pg_temp"],
                "direct_acl": expected_direct,
                "effective_roles": expected_roles
                if runtime_execute
                else ["vervfy_storage_lifecycle_owner"],
            }
            for _ in production_runner.UPLOAD_JOB_PROCESSING_SIGNATURES
        ]
        function_result = MagicMock()
        function_result.mappings.return_value.all.return_value = functions
        direct_memberships = MagicMock()
        direct_memberships.mappings.return_value.all.return_value = []
        membership_paths = MagicMock()
        membership_paths.mappings.return_value.all.return_value = []
        direct_result = MagicMock()
        direct_result.scalars.return_value.all.return_value = list(direct)
        connection.execute.side_effect = [
            function_result,
            direct_memberships,
            membership_paths,
            direct_result,
        ]
        return connection

    def test_processing_privileges_accept_exact_runtime_only_boundary(self):
        production_runner._check_upload_job_processing_privileges(
            self._connection(worker_execute=False), worker_execute=False
        )

    def test_processing_privileges_rejects_wrong_role_or_direct_table_access(self):
        cases = (
            {"worker_execute": True, "direct": (False, False)},
            {
                "worker_execute": False,
                "runtime_execute": False,
                "direct": (False, False),
            },
            {"worker_execute": False, "direct": (True, False)},
            {"worker_execute": False, "direct": (False, True)},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(
                MigrationBlocked, "Tenant-scoped|direct upload_jobs"
            ):
                production_runner._check_upload_job_processing_privileges(
                    self._connection(**kwargs), worker_execute=False
                )

    def test_0053_preflight_rejects_any_source_other_than_0052(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            "0051_supabase_upload_recon"
        ]
        with self.assertRaisesRegex(MigrationBlocked, "exact 0052 source"):
            production_runner._check_upload_job_worker_access_preflight(connection)


class ProductionTLSPreflightTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.pgconn = SimpleNamespace(ssl_in_use=True)
        self.connection.connection = SimpleNamespace(
            driver_connection=SimpleNamespace(pgconn=self.pgconn)
        )
        self.target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                query={"sslmode": "verify-full", "sslrootcert": "/test/ca.pem"},
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )

    def test_client_tls_passes_direct_and_session_preflight_without_server_ssl(self):
        for mode in ("direct", "session"):
            with self.subTest(mode=mode):
                self.connection.reset_mock()
                identity = MagicMock()
                identity.one.return_value = (
                    "postgres",
                    self.target.username,
                    self.target.username,
                    "public",
                    170000,
                )
                principal = MagicMock()
                role = MagicMock()
                role.__getitem__.return_value = (False,) * 5
                role.rolcanlogin = True
                principal.one_or_none.return_value = role
                privileges = MagicMock()
                privileges.one.return_value = (True,) * 4
                owned = MagicMock()
                owned.scalars.return_value = iter(REQUIRED_TABLES)
                version_owner = MagicMock()
                version_owner.scalar_one_or_none.return_value = self.target.username
                revision = MagicMock()
                revision.scalars.return_value.all.return_value = [START_REVISION]
                private_schema = MagicMock()
                private_schema.scalar_one.return_value = False
                self.connection.execute.side_effect = [
                    identity,
                    principal,
                    privileges,
                    owned,
                    version_owner,
                    revision,
                    private_schema,
                ]
                target = ProductionTarget(
                    self.target.url,
                    self.target.project_ref,
                    self.target.database,
                    self.target.username,
                    mode,
                )
                with patch("scripts.production_migration._check_role_graph") as graph:
                    preflight(self.connection, target)
                graph.assert_called_once_with(self.connection, target.username)
                for call in self.connection.execute.call_args_list:
                    self.assertNotIn("pg_stat_ssl", str(call.args[0]))

    def test_0047_preflight_checks_0046_source_and_function_contract(self):
        identity = MagicMock()
        identity.one.return_value = (
            "postgres",
            self.target.username,
            self.target.username,
            "public",
            170000,
        )
        principal = MagicMock()
        role = MagicMock()
        role.__getitem__.return_value = (False,) * 5
        role.rolcanlogin = True
        principal.one_or_none.return_value = role
        privileges = MagicMock()
        privileges.one.return_value = (True,) * 4
        owned = MagicMock()
        owned.scalars.return_value = iter(REQUIRED_TABLES)
        version_owner = MagicMock()
        version_owner.scalar_one_or_none.return_value = self.target.username
        revision = MagicMock()
        revision.scalars.return_value.all.return_value = [FOLLOWUP_START_REVISION]
        private_schema = MagicMock()
        private_schema.scalar_one.return_value = True
        private_schema_owner = MagicMock()
        private_schema_owner.scalar_one_or_none.return_value = self.target.username
        self.connection.execute.side_effect = [
            identity,
            principal,
            privileges,
            owned,
            version_owner,
            revision,
            private_schema,
            private_schema_owner,
        ]
        with (
            patch("scripts.production_migration._check_role_graph") as graph,
            patch(
                "scripts.production_migration._check_recording_guard_functions"
            ) as function_contract,
        ):
            preflight(self.connection, self.target, FOLLOWUP_TARGET_REVISION)
        graph.assert_called_once_with(self.connection, self.target.username)
        function_contract.assert_called_once_with(self.connection)

    def test_0049_read_only_preflight_checks_0048_acl_and_returns_inventory(self):
        identity = MagicMock()
        identity.one.return_value = (
            "postgres",
            self.target.username,
            self.target.username,
            "public",
            170000,
        )
        principal = MagicMock()
        role = MagicMock()
        role.__getitem__.return_value = (False,) * 5
        role.rolcanlogin = True
        principal.one_or_none.return_value = role
        privileges = MagicMock()
        privileges.one.return_value = (True,) * 4
        owned = MagicMock()
        owned.scalars.return_value = iter(REQUIRED_TABLES)
        version_owner = MagicMock()
        version_owner.scalar_one_or_none.return_value = self.target.username
        revision = MagicMock()
        revision.scalars.return_value.all.return_value = [
            UPLOAD_QUEUE_START_REVISION
        ]
        private_schema = MagicMock()
        private_schema.scalar_one.return_value = True
        private_schema_owner = MagicMock()
        private_schema_owner.scalar_one_or_none.return_value = self.target.username
        self.connection.execute.side_effect = [
            identity,
            principal,
            privileges,
            owned,
            version_owner,
            revision,
            private_schema,
            private_schema_owner,
        ]
        inventory = {
            "total": 4,
            "recoverable_pending": 1,
            "recoverable_processing": 1,
            "upload_at_limit": 1,
            "recoverable_artwork": 1,
            "table_bytes": 2048,
        }
        with (
            patch(
                "scripts.production_migration._check_recording_guard_functions"
            ),
            patch("scripts.production_migration._check_upload_queue_roles"),
            patch(
                "scripts.production_migration._check_cover_cache_reader_acl"
            ) as cache_acl,
            patch("scripts.production_migration._check_role_graph"),
            patch(
                "scripts.production_migration._upload_job_inventory",
                return_value=inventory,
            ),
        ):
            result = preflight(
                self.connection, self.target, UPLOAD_QUEUE_TARGET_REVISION
            )

        cache_acl.assert_called_once_with(self.connection, self.target.username)
        self.assertEqual(result, inventory)
        self.assertTrue(
            any(
                "SET TRANSACTION READ ONLY" in str(call.args[0])
                for call in self.connection.exec_driver_sql.call_args_list
            )
        )

    def test_0047_preflight_rejects_source_revision_mismatch(self):
        with patch("scripts.production_migration._verify_client_tls"):
            results = [MagicMock() for _ in range(6)]
            results[0].one.return_value = (
                "postgres",
                self.target.username,
                self.target.username,
                "public",
                170000,
            )
            principal = MagicMock()
            role = MagicMock()
            role.__getitem__.return_value = (False,) * 5
            role.rolcanlogin = True
            principal.one_or_none.return_value = role
            results[1] = principal
            results[2].one.return_value = (True,) * 4
            results[3].scalars.return_value = iter(REQUIRED_TABLES)
            results[4].scalar_one_or_none.return_value = self.target.username
            results[5].scalars.return_value.all.return_value = [START_REVISION]
            self.connection.execute.side_effect = results
            with self.assertRaisesRegex(MigrationBlocked, "Expected exactly"):
                preflight(self.connection, self.target, FOLLOWUP_TARGET_REVISION)

    def test_wrong_connected_database_identity_blocks_preflight(self):
        for label, identity in (
            ("database", ("other", self.target.username, self.target.username)),
            ("session user", ("postgres", "app_runtime", self.target.username)),
            ("current user", ("postgres", self.target.username, "app_runtime")),
        ):
            with self.subTest(label=label):
                self.connection.reset_mock()
                self.connection.execute.return_value.one.return_value = (
                    *identity,
                    "public",
                    170000,
                )
                with self.assertRaisesRegex(MigrationBlocked, "Connected"):
                    preflight(self.connection, self.target)

    def test_absent_tls_blocks_even_with_verify_full_configured(self):
        self.pgconn.ssl_in_use = False
        with self.assertRaisesRegex(MigrationBlocked, "did not negotiate TLS"):
            preflight(self.connection, self.target)
        self.connection.begin.assert_not_called()
        self.connection.execute.assert_not_called()

    def test_missing_or_ambiguous_tls_evidence_blocks(self):
        for pgconn in (
            SimpleNamespace(),
            None,
            *(SimpleNamespace(ssl_in_use=value) for value in (None, 1, "true")),
        ):
            with self.subTest(pgconn=pgconn):
                self.connection.connection.driver_connection.pgconn = pgconn
                with self.assertRaisesRegex(
                    MigrationBlocked, "evidence is unavailable"
                ):
                    preflight(self.connection, self.target)
        self.connection.begin.assert_not_called()
        self.connection.execute.assert_not_called()

    def test_unreadable_tls_evidence_blocks_without_exposing_driver_error(self):
        pgconn = MagicMock()
        type(pgconn).ssl_in_use = PropertyMock(
            side_effect=RuntimeError("sensitive connection details")
        )
        self.connection.connection.driver_connection.pgconn = pgconn
        with self.assertRaisesRegex(
            MigrationBlocked, "evidence is unavailable"
        ) as error:
            preflight(self.connection, self.target)
        self.assertNotIn("sensitive", str(error.exception))
        self.connection.execute.assert_not_called()


class ProductionAuthorizationTests(unittest.TestCase):
    def test_unexpected_error_reports_traceback_frames_without_sensitive_details(self):
        error_details = (
            "postgresql://runner:secret-password@db.example.com/postgres "
            "VERVFY_PRODUCTION_DATABASE_URL=secret-environment-value"
        )
        stderr = io.StringIO()
        with (
            patch.object(
                production_runner,
                "validate_migration_chain",
                side_effect=RuntimeError(error_details),
            ),
            redirect_stderr(stderr),
        ):
            result = production_runner.main(
                ["check", "--confirm-project-ref", PRODUCTION_PROJECT_REF]
            )

        output = stderr.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("production_migration.py", output)
        self.assertIn("in main", output)
        self.assertIn("RuntimeError", output)
        self.assertNotIn(error_details, output)
        self.assertNotIn("secret-password", output)
        self.assertNotIn("secret-environment-value", output)
        self.assertNotIn("db.example.com", output)

    def test_requires_exact_short_lived_future_expiry(self):
        now = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
        expiry = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        validate_authorization(expiry, now=now)
        for invalid in (
            (now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            (now + AUTHORIZATION_TTL + timedelta(seconds=1)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "2026-11-12T12:10:00+00:00",
            "not-a-time",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(MigrationBlocked):
                validate_authorization(invalid, now=now)

    def test_operation_is_pinned_to_requested_revisions(self):
        self.assertEqual(START_REVISION, "0045_recording_upload_recovery")
        self.assertEqual(TARGET_REVISION, "0046_account_rls_remediation")
        self.assertEqual(production_runner.AUTHORIZATION, TARGET_REVISION)
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(production_runner.ROOT, root, TARGET_REVISION)
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain()

    def test_0048_is_the_approved_linear_followup_and_0046_remains_supported(self):
        self.assertEqual(FOLLOWUP_START_REVISION, "0047_recording_claim_guards")
        self.assertEqual(FOLLOWUP_TARGET_REVISION, "0048_track_cover_cache_reader")
        self.assertEqual(
            AUTHORIZATIONS,
            (
                "0046_account_rls_remediation",
                "0048_track_cover_cache_reader",
                "0049_upload_queue_reconciliation",
                "0051_supabase_upload_recon",
                "0052_upload_job_access",
                "0053_upload_job_worker",
                "0054_b2_track_lookup_requires_live_track",
                "0055_listening_duration",
                "0056_managed_storage_cleanup_gate",
                "0057_b2_account_deletion_outbox",
                "0058_storage_cleanup_api_permissions",
                "0060_b2_deletion_item_scoped_claims",
                "0061_b2_deletion_held_item_replay",
                "0062_b2_deletion_all_accounts",
                "0063_upload_finalization_deletion_lock",
                "0064_protect_owner_a_account_deletion",
                "0065_protect_maintainer_storage_queue",
                "0066_terminal_cleanup_recovery",
                "0067_auditable_account_cleanup_holds",
            ),
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, FOLLOWUP_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(FOLLOWUP_TARGET_REVISION)

    def test_0049_is_the_approved_upload_queue_recovery_followup(self):
        self.assertEqual(UPLOAD_QUEUE_START_REVISION, "0048_track_cover_cache_reader")
        self.assertEqual(
            UPLOAD_QUEUE_TARGET_REVISION, "0049_upload_queue_reconciliation"
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, UPLOAD_QUEUE_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(UPLOAD_QUEUE_TARGET_REVISION)

    def test_0049_target_remains_pinned_through_latest_supported_revision(self):
        validate_against_latest_supported_history(UPLOAD_QUEUE_TARGET_REVISION)

    def test_0063_to_0067_targets_are_authorized_separately(self):
        targets = production_runner.ACCOUNT_DELETION_FOLLOWUP_TARGETS
        starts = production_runner.ACCOUNT_DELETION_FOLLOWUP_STARTS
        for target in targets:
            with self.subTest(target=target):
                self.assertIn(target, AUTHORIZATIONS)
                self.assertIn(starts[target], AUTHORIZATIONS)
                validate_against_latest_supported_history(target)
                args = production_runner._parser().parse_args(
                    [
                        "upgrade",
                        "--confirm-project-ref",
                        PRODUCTION_PROJECT_REF,
                        "--authorize-production-migration",
                        target,
                        "--authorization-expires-at",
                        "2099-01-01T00:00:00Z",
                    ]
                )
                self.assertEqual(args.authorize_production_migration, target)

    def test_runner_rejects_unknown_revision_tail(self):
        with (
            patch("sys.stderr", new_callable=io.StringIO),
            self.assertRaises(SystemExit),
        ):
            production_runner._parser().parse_args(
                [
                    "upgrade",
                    "--confirm-project-ref",
                    PRODUCTION_PROJECT_REF,
                    "--authorize-production-migration",
                    "0067_unreviewed_revision",
                    "--authorization-expires-at",
                    "2099-01-01T00:00:00Z",
                ]
            )

    def test_0051_is_only_authorized_from_exact_0049_source(self):
        self.assertEqual(
            UPLOAD_RECOVERY_START_REVISION,
            "0049_upload_queue_reconciliation",
        )
        self.assertEqual(
            UPLOAD_RECOVERY_TARGET_REVISION,
            "0051_supabase_upload_recon",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, UPLOAD_RECOVERY_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(UPLOAD_RECOVERY_TARGET_REVISION)

    def test_0052_access_migration_is_only_authorized_from_exact_0051_source(self):
        self.assertEqual(
            UPLOAD_ACCESS_START_REVISION,
            "0051_supabase_upload_recon",
        )
        self.assertEqual(
            UPLOAD_ACCESS_TARGET_REVISION,
            "0052_upload_job_access",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, UPLOAD_ACCESS_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(UPLOAD_ACCESS_TARGET_REVISION)

    def test_0053_worker_privilege_migration_is_only_authorized_from_0052(self):
        self.assertEqual(
            UPLOAD_WORKER_ACCESS_START_REVISION,
            "0052_upload_job_access",
        )
        self.assertEqual(
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            "0053_upload_job_worker",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT,
                root,
                UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(UPLOAD_WORKER_ACCESS_TARGET_REVISION)

    def test_0054_track_lookup_is_scoped_to_0053_and_current_history(self):
        from scripts.production_migration import TRACK_LOOKUP_TARGET_REVISION

        self.assertEqual(
            TRACK_LOOKUP_TARGET_REVISION,
            "0054_b2_track_lookup_requires_live_track",
        )
        validate_against_latest_supported_history(TRACK_LOOKUP_TARGET_REVISION)

    def test_0055_listening_duration_is_authorized_after_0054(self):
        from scripts.production_migration import LISTENING_DURATION_TARGET_REVISION

        self.assertEqual(
            LISTENING_DURATION_TARGET_REVISION,
            "0055_listening_duration",
        )
        validate_against_latest_supported_history(LISTENING_DURATION_TARGET_REVISION)
        args = production_runner._parser().parse_args(
            [
                "upgrade",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--authorize-production-migration",
                LISTENING_DURATION_TARGET_REVISION,
                "--authorization-expires-at",
                "2099-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(
            args.authorize_production_migration,
            LISTENING_DURATION_TARGET_REVISION,
        )

    def test_0056_cleanup_gate_is_authorized_after_0055_and_starts_closed(self):
        from scripts.production_migration import CLEANUP_GATE_TARGET_REVISION

        self.assertEqual(
            CLEANUP_GATE_TARGET_REVISION,
            "0056_managed_storage_cleanup_gate",
        )
        self.assertIn(ACCOUNT_DELETION_OUTBOX_TARGET_REVISION, production_runner.AUTHORIZATIONS)
        self.assertIn(ACCOUNT_DELETION_TARGET_REVISION, production_runner.AUTHORIZATIONS)
        validate_against_latest_supported_history(CLEANUP_GATE_TARGET_REVISION)
        args = production_runner._parser().parse_args(
            [
                "upgrade",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--authorize-production-migration",
                CLEANUP_GATE_TARGET_REVISION,
                "--authorization-expires-at",
                "2099-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(
            args.authorize_production_migration,
            CLEANUP_GATE_TARGET_REVISION,
        )

    def test_0057_b2_outbox_is_authorized_only_from_0056(self):
        self.assertEqual(
            ACCOUNT_DELETION_START_REVISION,
            "0056_managed_storage_cleanup_gate",
        )
        self.assertEqual(
            ACCOUNT_DELETION_OUTBOX_TARGET_REVISION,
            "0057_b2_account_deletion_outbox",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, ACCOUNT_DELETION_OUTBOX_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(ACCOUNT_DELETION_OUTBOX_TARGET_REVISION)

    def test_0058_storage_permissions_are_authorized_only_after_0057(self):
        self.assertEqual(
            ACCOUNT_DELETION_PERMISSIONS_START_REVISION,
            "0057_b2_account_deletion_outbox",
        )
        self.assertEqual(
            ACCOUNT_DELETION_TARGET_REVISION,
            "0058_storage_cleanup_api_permissions",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, ACCOUNT_DELETION_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(ACCOUNT_DELETION_TARGET_REVISION)
        args = production_runner._parser().parse_args(
            [
                "upgrade",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--authorize-production-migration",
                ACCOUNT_DELETION_TARGET_REVISION,
                "--authorization-expires-at",
                "2099-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(
            args.authorize_production_migration,
            ACCOUNT_DELETION_TARGET_REVISION,
        )

    def test_0060_item_scoped_deletion_claims_are_authorized_only_after_0058(self):
        from scripts.production_migration import (
            ACCOUNT_DELETION_CLAIMS_START_REVISION,
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
        )

        self.assertEqual(
            ACCOUNT_DELETION_CLAIMS_START_REVISION,
            "0059_b2_deletion_claim_scope",
        )
        self.assertEqual(
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            "0060_b2_deletion_item_scoped_claims",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, ACCOUNT_DELETION_CLAIMS_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(ACCOUNT_DELETION_CLAIMS_TARGET_REVISION)

        args = production_runner._parser().parse_args(
            [
                "upgrade",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--authorize-production-migration",
                ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
                "--authorization-expires-at",
                "2099-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(
            args.authorize_production_migration,
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
        )

    def test_0061_held_item_replay_is_authorized_after_0060(self):
        from scripts.production_migration import (
            ACCOUNT_DELETION_CLAIMS_TARGET_REVISION,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
        )

        self.assertEqual(
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
            "0061_b2_deletion_held_item_replay",
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, ACCOUNT_DELETION_REPLAY_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(ACCOUNT_DELETION_REPLAY_TARGET_REVISION)

        args = production_runner._parser().parse_args(
            [
                "upgrade",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--authorize-production-migration",
                ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
                "--authorization-expires-at",
                "2099-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(
            args.authorize_production_migration,
            ACCOUNT_DELETION_REPLAY_TARGET_REVISION,
        )

    def test_0062_all_account_claims_are_authorized_after_0061(self):
        target = production_runner.ACCOUNT_DELETION_SCOPE_TARGET_REVISION
        self.assertEqual(
            production_runner.ACCOUNT_DELETION_SCOPE_START_REVISION,
            "0061_b2_deletion_held_item_replay",
        )
        self.assertEqual(target, "0062_b2_deletion_all_accounts")
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(production_runner.ROOT, root, target)
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(target)

        args = production_runner._parser().parse_args(
            [
                "upgrade",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--authorize-production-migration",
                target,
                "--authorization-expires-at",
                "2099-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(args.authorize_production_migration, target)

    def test_followup_postflight_accepts_each_reviewed_storage_queue_guard(self):
        owner_a = production_runner.HELD_B2_DELETION_OWNER
        maintainer = production_runner.PROTECTED_B2_DELETION_OWNER
        matcher = production_runner._matches_protected_storage_queue_guard
        owner_a_guard = f"IF actor='{owner_a}' THEN"
        both_accounts_guard = (
            f"IF actor IN ('{maintainer}','{owner_a}') THEN"
        )
        self.assertTrue(matcher(
            owner_a_guard,
            production_runner.ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION,
        ))
        self.assertFalse(matcher(
            both_accounts_guard,
            production_runner.ACCOUNT_DELETION_OWNER_GUARD_TARGET_REVISION,
        ))
        self.assertTrue(matcher(
            both_accounts_guard,
            production_runner.ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION,
        ))
        self.assertFalse(matcher(
            owner_a_guard,
            production_runner.ACCOUNT_DELETION_MAINTAINER_GUARD_TARGET_REVISION,
        ))

    def test_authorization_accepts_only_the_exact_approved_target_revisions(self):
        check_args = production_runner._parser().parse_args(
            [
                "check",
                "--confirm-project-ref",
                PRODUCTION_PROJECT_REF,
                "--target-revision",
                FOLLOWUP_TARGET_REVISION,
            ]
        )
        self.assertEqual(check_args.target_revision, FOLLOWUP_TARGET_REVISION)
        args = [
            "upgrade",
            "--confirm-project-ref",
            PRODUCTION_PROJECT_REF,
            "--authorize-production-migration",
            production_runner.AUTHORIZATION,
            "--authorization-expires-at",
            "2099-01-01T00:00:00Z",
        ]
        parsed = production_runner._parser().parse_args(args)
        self.assertEqual(
            parsed.authorize_production_migration, production_runner.AUTHORIZATION
        )
        args[4] = FOLLOWUP_TARGET_REVISION
        parsed_followup = production_runner._parser().parse_args(args)
        self.assertEqual(
            parsed_followup.authorize_production_migration,
            FOLLOWUP_TARGET_REVISION,
        )
        args[4] = UPLOAD_QUEUE_TARGET_REVISION
        parsed_queue = production_runner._parser().parse_args(args)
        self.assertEqual(
            parsed_queue.authorize_production_migration,
            UPLOAD_QUEUE_TARGET_REVISION,
        )
        args[4] = UPLOAD_RECOVERY_TARGET_REVISION
        parsed_recovery = production_runner._parser().parse_args(args)
        self.assertEqual(
            parsed_recovery.authorize_production_migration,
            UPLOAD_RECOVERY_TARGET_REVISION,
        )
        args[4] = UPLOAD_ACCESS_TARGET_REVISION
        parsed_access = production_runner._parser().parse_args(args)
        self.assertEqual(
            parsed_access.authorize_production_migration,
            UPLOAD_ACCESS_TARGET_REVISION,
        )
        args[4] = UPLOAD_WORKER_ACCESS_TARGET_REVISION
        parsed_worker = production_runner._parser().parse_args(args)
        self.assertEqual(
            parsed_worker.authorize_production_migration,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
        )
        for target in production_runner.ACCOUNT_DELETION_FOLLOWUP_TARGETS:
            args[4] = target
            parsed_followup = production_runner._parser().parse_args(args)
            self.assertEqual(
                parsed_followup.authorize_production_migration, target
            )

        for unauthorized in (
            "0045_recording_upload_recovery..0046_account_rls_remediation",
            "0019_track_listens..0046_account_rls_remediation",
            "0044_b2_multi_account_inventory..0046_account_rls_remediation",
            "0045_recording_upload_recovery",
            "0045_recording_upload_recovery..0047_unreviewed",
            "0047_unreviewed",
            "0048_unreviewed",
            "0050_unreviewed",
        ):
            with (
                self.subTest(authorization=unauthorized),
                patch("sys.stderr", new_callable=io.StringIO),
                self.assertRaises(SystemExit),
            ):
                production_runner._parser().parse_args(
                    [*args[:4], unauthorized, *args[5:]]
                )

    def test_wrong_project_confirmation_blocks_before_check_or_upgrade(self):
        target = ProductionTarget(
            url=URL.create("postgresql+psycopg"),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        with (
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "load_target", return_value=target),
            patch.object(production_runner, "run_check") as run_check,
            patch.object(production_runner, "run_upgrade") as run_upgrade,
            redirect_stderr(io.StringIO()),
        ):
            result = production_runner.main(
                ["check", "--confirm-project-ref", "abcdefghijklmnopqrst"]
            )
        self.assertEqual(result, 1)
        run_check.assert_not_called()
        run_upgrade.assert_not_called()

    def test_0049_cli_forwards_explicit_writer_drain_confirmation(self):
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        expiry = "2099-01-01T00:00:00Z"
        with (
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "load_target", return_value=target),
            patch.object(production_runner, "validate_authorization"),
            patch.object(production_runner, "run_upgrade") as run_upgrade,
        ):
            result = production_runner.main(
                [
                    "upgrade",
                    "--confirm-project-ref",
                    PRODUCTION_PROJECT_REF,
                    "--authorize-production-migration",
                    UPLOAD_QUEUE_TARGET_REVISION,
                    "--authorization-expires-at",
                    expiry,
                    "--confirm-all-writers-stopped",
                ]
            )

        self.assertEqual(result, 0)
        run_upgrade.assert_called_once_with(
            target,
            expiry,
            UPLOAD_QUEUE_TARGET_REVISION,
            writers_stopped=True,
        )

    def test_phase5_upgrade_requires_writer_confirmation_before_connection(self):
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
            connection_mode="direct",
        )
        with patch.object(production_runner, "_engine") as engine, self.assertRaisesRegex(
            MigrationBlocked, "writers are stopped"
        ):
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_RECOVERY_TARGET_REVISION,
            )
        engine.assert_not_called()

    def test_0049_upgrade_requires_writer_confirmation_before_connection(self):
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
            connection_mode="direct",
        )
        with (
            patch.object(production_runner, "_engine") as engine,
            self.assertRaisesRegex(
                MigrationBlocked, "worker processes are stopped"
            ),
        ):
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_QUEUE_TARGET_REVISION,
            )
        engine.assert_not_called()

    def test_0053_upgrade_requires_writer_confirmation_before_connection(self):
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
            connection_mode="direct",
        )
        with patch.object(production_runner, "_engine") as engine, self.assertRaisesRegex(
            MigrationBlocked, "writers are stopped"
        ):
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_WORKER_ACCESS_TARGET_REVISION,
            )
        engine.assert_not_called()

    def test_0049_upgrade_stops_before_alembic_when_writer_sessions_remain(self):
        connection = MagicMock()
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(production_runner, "preflight"),
            patch.object(
                production_runner,
                "_check_upload_writers_drained",
                side_effect=MigrationBlocked(
                    "Upload writers or worker database sessions are not drained"
                ),
            ) as drain_check,
            patch("alembic.command.upgrade") as upgrade,
            self.assertRaisesRegex(MigrationBlocked, "not drained"),
        ):
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_QUEUE_TARGET_REVISION,
                writers_stopped=True,
            )
        drain_check.assert_called_once_with(connection)
        upgrade.assert_not_called()

    def test_0053_upgrade_stops_before_alembic_when_writer_sessions_remain(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            UPLOAD_WORKER_ACCESS_START_REVISION
        ]
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(production_runner, "preflight"),
            patch.object(production_runner, "_check_upload_job_worker_access_preflight"),
            patch.object(production_runner, "_acquire_upload_job_writer_gate"),
            patch.object(
                production_runner,
                "_check_upload_writers_drained",
                side_effect=MigrationBlocked(
                    "Upload writers or worker database sessions are not drained"
                ),
            ) as drain_check,
            patch("alembic.command.upgrade") as upgrade,
            self.assertRaisesRegex(MigrationBlocked, "not drained"),
        ):
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_WORKER_ACCESS_TARGET_REVISION,
                writers_stopped=True,
            )
        drain_check.assert_called_once_with(connection)
        upgrade.assert_not_called()

    def test_confirmed_0049_upgrade_checks_drain_and_verifies_postflight(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            UPLOAD_QUEUE_TARGET_REVISION
        ]
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        security = ("upload-jobs-rls",)
        inventory = {
            "total": 1,
            "recoverable_pending": 1,
            "recoverable_processing": 0,
            "upload_at_limit": 0,
            "recoverable_artwork": 0,
            "table_bytes": 1000,
        }
        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(production_runner, "preflight"),
            patch.object(production_runner, "validate_authorization"),
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "_check_upload_writers_drained") as drain,
            patch.object(
                production_runner,
                "_upload_queue_security_snapshot",
                return_value=security,
            ),
            patch.object(
                production_runner,
                "_upload_job_inventory",
                return_value=inventory,
            ),
            patch.object(
                production_runner, "_verify_upload_queue_postflight"
            ) as verify,
            patch("alembic.config.Config") as config_class,
            patch("alembic.command.upgrade") as upgrade,
            patch.dict("os.environ", {}, clear=False),
        ):
            config_class.return_value.attributes = {}
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_QUEUE_TARGET_REVISION,
                writers_stopped=True,
            )

        drain.assert_called_once_with(connection)
        verify.assert_called_once_with(connection, security, inventory)
        upgrade.assert_called_once_with(
            config_class.return_value, UPLOAD_QUEUE_TARGET_REVISION
        )

    def test_confirmed_0053_upgrade_checks_drain_and_verifies_acl_postflight(self):
        connection = MagicMock()
        revisions = iter(
            [
                [UPLOAD_WORKER_ACCESS_START_REVISION],
                [UPLOAD_WORKER_ACCESS_TARGET_REVISION],
            ]
        )

        def execute(statement, params=None):
            if "version_num" in str(statement):
                result = MagicMock()
                result.scalars.return_value.all.return_value = next(revisions)
                return result
            result = MagicMock()
            if "SELECT\n                                    (SELECT count(*)" in str(statement):
                result.one.return_value = (1, 2, 3, 4)
            return result

        connection.execute.side_effect = execute
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )

        def preflight_after_revision_commit(*_args):
            self.assertEqual(connection.commit.call_count, 2)

        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(
                production_runner,
                "preflight",
                side_effect=preflight_after_revision_commit,
            ) as check_preflight,
            patch.object(production_runner, "validate_authorization"),
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "_check_upload_job_worker_access_preflight"),
            patch.object(production_runner, "_acquire_upload_job_writer_gate") as acquire_gate,
            patch.object(production_runner, "_check_upload_writers_drained") as drain,
            patch.object(
                production_runner,
                "_upload_recovery_security_snapshot",
                return_value=("security",),
            ),
            patch.object(
                production_runner,
                "_verify_upload_recovery_postflight",
            ) as verify_recovery,
            patch.object(
                production_runner,
                "_verify_upload_job_worker_access_postflight",
            ) as verify_acl,
            patch.object(production_runner, "_disable_upload_job_maintenance_gate") as disable_gate,
            patch(
                "scripts.storage_production_migration._check_storage_acl_inventory"
            ) as verify_storage_inventory,
            patch("alembic.config.Config") as config_class,
            patch("alembic.command.upgrade") as upgrade,
            patch.dict("os.environ", {}, clear=False),
        ):
            config_class.return_value.attributes = {}
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                UPLOAD_WORKER_ACCESS_TARGET_REVISION,
                writers_stopped=True,
            )

        drain.assert_called_once_with(connection)
        acquire_gate.assert_called_once_with(connection)
        check_preflight.assert_called_once_with(
            connection, target, UPLOAD_WORKER_ACCESS_TARGET_REVISION
        )
        verify_recovery.assert_called_once_with(
            connection,
            ("security",),
            (1, 2, 3, 4),
            target_revision=UPLOAD_WORKER_ACCESS_TARGET_REVISION,
        )
        verify_acl.assert_called_once_with(connection)
        disable_gate.assert_called_once_with(connection)
        verify_storage_inventory.assert_called_once()
        upgrade.assert_called_once_with(
            config_class.return_value,
            UPLOAD_WORKER_ACCESS_TARGET_REVISION,
        )

    def test_expired_authorization_blocks_before_upgrade(self):
        target = ProductionTarget(
            url=URL.create("postgresql+psycopg"),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        with (
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "load_target", return_value=target),
            patch.object(production_runner, "run_upgrade") as run_upgrade,
            redirect_stderr(io.StringIO()),
        ):
            result = production_runner.main(
                [
                    "upgrade",
                    "--confirm-project-ref",
                    PRODUCTION_PROJECT_REF,
                    "--authorize-production-migration",
                    production_runner.AUTHORIZATION,
                    "--authorization-expires-at",
                    "2000-01-01T00:00:00Z",
                ]
            )
        self.assertEqual(result, 1)
        run_upgrade.assert_not_called()

    def test_expired_0047_authorization_blocks_before_upgrade(self):
        target = ProductionTarget(
            url=URL.create("postgresql+psycopg"),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        with (
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "load_target", return_value=target),
            patch.object(production_runner, "run_upgrade") as run_upgrade,
            redirect_stderr(io.StringIO()),
        ):
            result = production_runner.main(
                [
                    "upgrade",
                    "--confirm-project-ref",
                    PRODUCTION_PROJECT_REF,
                    "--authorize-production-migration",
                    FOLLOWUP_TARGET_REVISION,
                    "--authorization-expires-at",
                    "2000-01-01T00:00:00Z",
                ]
            )
        self.assertEqual(result, 1)
        run_upgrade.assert_not_called()

    def test_wrong_project_ref_blocks_0047_before_upgrade(self):
        target = ProductionTarget(
            url=URL.create("postgresql+psycopg"),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        with (
            patch.object(production_runner, "validate_migration_chain"),
            patch.object(production_runner, "load_target", return_value=target),
            patch.object(production_runner, "run_upgrade") as run_upgrade,
            redirect_stderr(io.StringIO()),
        ):
            result = production_runner.main(
                [
                    "upgrade",
                    "--confirm-project-ref",
                    "abcdefghijklmnopqrst",
                    "--authorize-production-migration",
                    FOLLOWUP_TARGET_REVISION,
                    "--authorization-expires-at",
                    "2099-01-01T00:00:00Z",
                ]
            )
        self.assertEqual(result, 1)
        run_upgrade.assert_not_called()

    def test_upgrade_uses_direct_login_and_dedicated_runner_connection(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            TARGET_REVISION
        ]
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )

        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(production_runner, "preflight"),
            patch.object(production_runner, "validate_authorization"),
            patch.object(production_runner, "validate_migration_chain"),
            patch("alembic.config.Config") as config_class,
            patch("alembic.command.upgrade") as upgrade,
            patch.dict("os.environ", {}, clear=False),
        ):
            config_class.return_value.attributes = {}
            production_runner.run_upgrade(target, "2099-01-01T00:00:00Z")

        config = config_class.return_value
        self.assertIs(config.attributes["connection"], connection)
        self.assertIs(config.attributes["vervfy_production_migration_runner"], True)
        upgrade.assert_called_once_with(config, TARGET_REVISION)

    def test_authorized_0047_upgrade_uses_exact_revision_and_postflight(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            FOLLOWUP_TARGET_REVISION
        ]
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        target = ProductionTarget(
            url=URL.create(
                "postgresql+psycopg",
                username="vervfy_prod_migrator",
                password="placeholder-secret",
                host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
                port=5432,
                database="postgres",
            ),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )

        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(production_runner, "preflight") as preflight_check,
            patch.object(production_runner, "validate_authorization"),
            patch.object(production_runner, "validate_migration_chain") as chain_check,
            patch("alembic.config.Config") as config_class,
            patch("alembic.command.upgrade") as upgrade,
            patch.dict("os.environ", {}, clear=False),
        ):
            config_class.return_value.attributes = {}
            production_runner.run_upgrade(
                target,
                "2099-01-01T00:00:00Z",
                FOLLOWUP_TARGET_REVISION,
            )

        config = config_class.return_value
        self.assertIs(config.attributes["connection"], connection)
        self.assertIs(config.attributes["vervfy_production_migration_runner"], True)
        preflight_check.assert_called_once_with(
            connection, target, FOLLOWUP_TARGET_REVISION
        )
        chain_check.assert_called_once_with(FOLLOWUP_TARGET_REVISION)
        upgrade.assert_called_once_with(config, FOLLOWUP_TARGET_REVISION)

    def test_newer_checkout_does_not_expand_production_authorization(self):
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(production_runner.ROOT, root, TARGET_REVISION)
            (root / "alembic" / "versions" / "0047_unreviewed.py").write_text(
                'revision = "0047_unreviewed"\n'
                'down_revision = "0046_account_rls_remediation"\n'
                "branch_labels = None\n"
                "depends_on = None\n",
                encoding="utf-8",
            )
            with patch.object(
                production_runner, "ROOT", root
            ), self.assertRaisesRegex(MigrationBlocked, "reviewed linear chain"):
                validate_migration_chain()

        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, FOLLOWUP_TARGET_REVISION
            )
            (root / "alembic" / "versions" / "0048_unreviewed.py").write_text(
                'revision = "0048_unreviewed"\n'
                'down_revision = "0048_track_cover_cache_reader"\n'
                "branch_labels = None\n"
                "depends_on = None\n",
                encoding="utf-8",
            )
            with patch.object(
                production_runner, "ROOT", root
            ), self.assertRaisesRegex(MigrationBlocked, "reviewed linear chain"):
                validate_migration_chain(FOLLOWUP_TARGET_REVISION)

    def test_multiple_heads_are_rejected(self):
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(production_runner.ROOT, root, TARGET_REVISION)
            (root / "alembic" / "versions" / "0047_unreviewed_branch.py").write_text(
                'revision = "0047_unreviewed_branch"\n'
                'down_revision = "0045_recording_upload_recovery"\n'
                "branch_labels = None\n"
                "depends_on = None\n",
                encoding="utf-8",
            )
            with patch.object(
                production_runner, "ROOT", root
            ), self.assertRaisesRegex(MigrationBlocked, "reviewed linear chain"):
                validate_migration_chain()


class CoverCacheMigrationVerificationTests(unittest.TestCase):
    def test_0048_verifies_array_argument_by_catalog_type(self):
        import importlib.util

        migration_path = (
            production_runner.ROOT
            / "alembic"
            / "versions"
            / "0048_track_cover_cache_reader.py"
        )
        spec = importlib.util.spec_from_file_location(
            "migration_0048_track_cover_cache_reader", migration_path
        )
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        bind = MagicMock()
        bind.dialect.name = "postgresql"
        bind.exec_driver_sql.return_value.scalar_one.return_value = (
            "vervfy_prod_migrator"
        )
        bind.execute.return_value.one.return_value = SimpleNamespace(
            schema_owner="vervfy_prod_migrator",
            function_owner="vervfy_rls_data_owner",
            function_security_definer=True,
            function_stable=True,
            owner_schema_create=False,
            runtime_schema_usage=True,
            runtime_function_execute=True,
            owner_cache_select=True,
            anon_schema_usage=False,
            authenticated_schema_usage=False,
            service_schema_usage=False,
            anon_function_execute=False,
            authenticated_function_execute=False,
            service_function_execute=False,
        )

        with (
            patch.object(migration.op, "get_bind", return_value=bind),
            patch.object(migration.op, "execute"),
        ):
            migration.upgrade()

        verification_sql = str(bind.execute.call_args.args[0])
        self.assertIn("function.pronargs = 1", verification_sql)
        self.assertIn(
            "function.proargtypes[0] = 'text[]'::pg_catalog.regtype",
            verification_sql,
        )
        self.assertNotIn("pg_get_function_identity_arguments", verification_sql)

    def test_0048_live_acl_verifier_accepts_only_intended_access(self):
        facts = SimpleNamespace(
            schema_owner="vervfy_prod_migrator",
            function_exists=True,
            function_owner="vervfy_rls_data_owner",
            security_definer=True,
            stable=True,
            proconfig=("search_path=pg_catalog, pg_temp",),
            runtime_schema_usage=True,
            runtime_schema_create=False,
            owner_schema_create=False,
            runtime_execute=True,
            owner_cache_select=True,
            runtime_cache_select=False,
            runtime_cache_insert=False,
            runtime_cache_update=False,
            runtime_cache_delete=False,
            exposed_cache_access=False,
            anon_schema_usage=False,
            authenticated_schema_usage=False,
            service_schema_usage=False,
            anon_execute=False,
            authenticated_execute=False,
            service_execute=False,
            public_schema_usage=False,
            public_execute=False,
            public_cache_access=False,
        )
        connection = MagicMock()
        connection.execute.return_value.one_or_none.return_value = facts

        production_runner._check_cover_cache_reader_acl(
            connection, "vervfy_prod_migrator"
        )

    def test_0048_live_acl_verifier_blocks_unexpected_runtime_table_access(self):
        facts = SimpleNamespace(
            schema_owner="vervfy_prod_migrator",
            function_exists=True,
            function_owner="vervfy_rls_data_owner",
            security_definer=True,
            stable=True,
            proconfig=("search_path=pg_catalog, pg_temp",),
            runtime_schema_usage=True,
            runtime_schema_create=False,
            owner_schema_create=False,
            runtime_execute=True,
            owner_cache_select=True,
            runtime_cache_select=False,
            runtime_cache_insert=True,
            runtime_cache_update=False,
            runtime_cache_delete=False,
            exposed_cache_access=False,
            anon_schema_usage=False,
            authenticated_schema_usage=False,
            service_schema_usage=False,
            anon_execute=False,
            authenticated_execute=False,
            service_execute=False,
            public_schema_usage=False,
            public_execute=False,
            public_cache_access=False,
        )
        connection = MagicMock()
        connection.execute.return_value.one_or_none.return_value = facts

        with self.assertRaisesRegex(MigrationBlocked, "direct cache access"):
            production_runner._check_cover_cache_reader_acl(
                connection, "vervfy_prod_migrator"
            )

    def test_upload_job_inventory_reports_aggregates_without_row_details(self):
        connection = MagicMock()
        connection.execute.return_value.mappings.return_value.one.return_value = {
            "total": 12,
            "recoverable_pending": 3,
            "recoverable_processing": 2,
            "upload_at_limit": 4,
            "recoverable_artwork": 1,
            "table_bytes": 4096,
        }

        inventory = production_runner._upload_job_inventory(connection)

        self.assertEqual(inventory["total"], 12)
        self.assertEqual(inventory["recoverable_pending"], 3)
        self.assertEqual(inventory["recoverable_processing"], 2)
        self.assertEqual(inventory["upload_at_limit"], 4)
        self.assertEqual(inventory["recoverable_artwork"], 1)
        self.assertEqual(inventory["table_bytes"], 4096)
        query = str(connection.execute.call_args.args[0])
        self.assertIn("count(*) FILTER", query)
        self.assertNotIn("SELECT user_id", query)
        self.assertNotIn("filename", query)

    def test_upload_writer_drain_check_blocks_any_writer_or_worker_session(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            "storage_cleanup_worker"
        ]

        with self.assertRaisesRegex(
            MigrationBlocked, "not drained: storage_cleanup_worker"
        ):
            production_runner._check_upload_writers_drained(connection)

        query = str(connection.execute.call_args.args[0])
        self.assertIn("pg_stat_activity", query)
        self.assertIn("storage_cleanup_worker", query)
        self.assertIn("has_table_privilege", query)
        self.assertIn("NOT login.rolsuper", query)

    def test_pg_net_worker_exclusion_matches_exact_identity(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = []

        production_runner._check_upload_writers_drained(connection)

        query = str(connection.execute.call_args.args[0])
        self.assertIn("activity.usename = 'postgres'", query)
        self.assertIn("activity.application_name = 'pg_net 0.20.4'", query)
        self.assertIn(
            "activity.backend_type = 'pg_net 0.20.4 worker'", query
        )

    def test_postgres_writer_session_still_blocks_drain_check(self):
        connection = MagicMock()
        connection.execute.return_value.scalars.return_value.all.return_value = [
            "postgres"
        ]

        with self.assertRaisesRegex(
            MigrationBlocked, "not drained: postgres"
        ):
            production_runner._check_upload_writers_drained(connection)

    def test_read_only_check_can_report_writer_drain(self):
        target = ProductionTarget(
            url=URL.create("postgresql+psycopg"),
            project_ref=PRODUCTION_PROJECT_REF,
            database="postgres",
            username="vervfy_prod_migrator",
        )
        connection = MagicMock()
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        inventory = {"total": 0}
        with (
            patch.object(production_runner, "_engine", return_value=engine),
            patch.object(
                production_runner, "preflight", return_value=inventory
            ) as preflight_check,
            patch.object(
                production_runner, "_check_upload_writers_drained"
            ) as drain_check,
        ):
            result = production_runner.run_check(
                target,
                UPLOAD_QUEUE_TARGET_REVISION,
                check_writers_drained=True,
            )

        self.assertEqual(result, inventory)
        preflight_check.assert_called_once_with(
            connection, target, UPLOAD_QUEUE_TARGET_REVISION
        )
        drain_check.assert_called_once_with(connection)
        self.assertIn(
            "SET TRANSACTION READ ONLY",
            str(connection.exec_driver_sql.call_args.args[0]),
        )


class TestCoverCachePrivilegeOrdering:
    def test_function_grants_happen_while_acting_as_function_owner(self):
        migration = Path(
            "alembic/versions/0048_track_cover_cache_reader.py"
        ).read_text()

        statements = [
            'op.execute(f"SET LOCAL ROLE {OWNER}")',
            'op.execute(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC,{exposed}")',
            'op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {APP_RUNTIME}")',
            'op.execute("RESET ROLE")',
            'op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER}")',
        ]

        positions = [migration.index(statement) for statement in statements]
        assert positions == sorted(positions)


class B2DeletionClaimsPreflightTests(unittest.TestCase):
    def test_0060_requires_exact_0059_source_revision(self):
        self.assertEqual(
            production_runner.ACCOUNT_DELETION_CLAIMS_START_REVISION,
            "0059_b2_deletion_claim_scope",
        )
        connection = MagicMock()
        connection.execute.return_value.scalar_one.return_value = True
        with patch.object(
            production_runner,
            "_verify_b2_deletion_claim_function_security",
        ) as verify:
            production_runner._check_b2_deletion_claims_preflight(
                connection, production_runner.ACCOUNT_DELETION_CLAIMS_TARGET_REVISION
            )
        verify.assert_called_once_with(
            connection,
            "0059_b2_deletion_claim_scope",
            require_gate_closed=True,
        )

    def test_0061_requires_exact_0060_source_revision_without_gate_requirement(self):
        self.assertEqual(
            production_runner.ACCOUNT_DELETION_REPLAY_START_REVISION,
            "0060_b2_deletion_item_scoped_claims",
        )
        connection = MagicMock()
        connection.execute.return_value.scalar_one.return_value = True
        with patch.object(
            production_runner,
            "_verify_b2_deletion_claim_function_security",
        ) as verify:
            production_runner._check_b2_deletion_claims_preflight(
                connection, production_runner.ACCOUNT_DELETION_REPLAY_TARGET_REVISION
            )
        verify.assert_called_once_with(
            connection,
            "0060_b2_deletion_item_scoped_claims",
            require_gate_closed=False,
        )

    def test_0062_requires_exact_0061_source_revision_and_closed_gate(self):
        connection = MagicMock()
        connection.execute.return_value.scalar_one.return_value = True
        with patch.object(
            production_runner,
            "_verify_b2_deletion_claim_function_security",
        ) as verify:
            production_runner._check_b2_deletion_claims_preflight(
                connection,
                production_runner.ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            )
        verify.assert_called_once_with(
            connection,
            "0061_b2_deletion_held_item_replay",
            require_gate_closed=True,
        )

    def test_0062_postflight_requires_all_owners_except_protected_maintainer(self):
        protected_owner = production_runner.PROTECTED_B2_DELETION_OWNER
        held_owner = production_runner.HELD_B2_DELETION_OWNER
        definition = (
            "WHERE r.status IN ('pending','processing','held') "
            f"AND r.owner NOT IN ('{protected_owner}','{held_owner}')"
        )

        def successful_postflight_connection(claim_definition):
            connection = MagicMock()
            claim_result = MagicMock()
            claim_result.scalar_one.return_value = claim_definition
            guard_result = MagicMock()
            guard_result.one_or_none.return_value = (
                "vervfy_b2_deletion_owner",
                True,
                ["search_path=pg_catalog, pg_temp"],
                False,
                False,
                False,
                False,
                True,
                f"IF OLD.id='{protected_owner}' THEN RAISE EXCEPTION",
            )
            connection.execute.side_effect = [claim_result, guard_result]
            return connection

        connection = successful_postflight_connection(definition)
        with patch.object(
            production_runner,
            "_verify_b2_deletion_claim_function_security",
        ):
            production_runner._verify_b2_deletion_claims_postflight(
                connection,
                production_runner.ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            )

        connection = successful_postflight_connection(
            "WHERE r.status IN ('pending','processing','held')"
        )
        with patch.object(
            production_runner,
            "_verify_b2_deletion_claim_function_security",
        ), self.assertRaises(MigrationBlocked):
            production_runner._verify_b2_deletion_claims_postflight(
                connection,
                production_runner.ACCOUNT_DELETION_SCOPE_TARGET_REVISION,
            )
