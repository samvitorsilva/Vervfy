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
    FOLLOWUP_START_REVISION,
    FOLLOWUP_TARGET_REVISION,
    PRODUCTION_PROJECT_REF,
    REQUIRED_TABLES,
    START_REVISION,
    TARGET_REVISION,
    MigrationBlocked,
    ProductionTarget,
    load_target,
    preflight,
    validate_authorization,
    validate_migration_chain,
)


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
        self.assertEqual(
            target.url.host, f"db.{PRODUCTION_PROJECT_REF}.supabase.co"
        )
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

        with patch.object(production_runner, "_engine") as engine:
            with self.assertRaisesRegex(MigrationBlocked, "direct vervfy_prod_migrator"):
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
            ("wrong pooler host", valid_url.set(host="aws-0-us-west-1.pooler.supabase.com")),
            ("transaction-pooling port", valid_url.set(port=6543)),
            ("wrong database", valid_url.set(database="other")),
            (
                "unverified TLS",
                valid_url.set(query={"sslmode": "require", "sslrootcert": str(self.ca)}),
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
            with self.subTest(name=name):
                with self.assertRaises(MigrationBlocked):
                    load_target({**self.env, name: value})

    def test_rejects_non_verifying_tls(self):
        self.env["VERVFY_PRODUCTION_DATABASE_URL"] = self.env[
            "VERVFY_PRODUCTION_DATABASE_URL"
        ].replace("verify-full", "require")
        with self.assertRaisesRegex(MigrationBlocked, "sslmode=verify-full"):
            load_target(self.env)

    def test_rejects_database_url_fallback_and_libpq_overrides(self):
        for name in ("DATABASE_URL", "PGHOST", "PGSSLMODE"):
            with self.subTest(name=name):
                with self.assertRaises(MigrationBlocked):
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
            with self.subTest(label=label):
                with self.assertRaisesRegex(MigrationBlocked, "PGSSLROOTCERT"):
                    load_target({**self.env, "PGSSLROOTCERT": path})

        with patch.object(production_runner.os, "access", return_value=False):
            with self.assertRaisesRegex(MigrationBlocked, "PGSSLROOTCERT"):
                load_target(self.env)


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
                    "postgres", self.target.username, self.target.username,
                    "public", 170000,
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
                    identity, principal, privileges, owned, version_owner,
                    revision, private_schema,
                ]
                target = ProductionTarget(
                    self.target.url, self.target.project_ref,
                    self.target.database, self.target.username, mode,
                )
                with patch("scripts.production_migration._check_role_graph") as graph:
                    preflight(self.connection, target)
                graph.assert_called_once_with(self.connection, target.username)
                for call in self.connection.execute.call_args_list:
                    self.assertNotIn("pg_stat_ssl", str(call.args[0]))

    def test_0047_preflight_checks_0046_source_and_function_contract(self):
        identity = MagicMock()
        identity.one.return_value = (
            "postgres", self.target.username, self.target.username, "public", 170000,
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

    def test_0047_preflight_rejects_source_revision_mismatch(self):
        with patch("scripts.production_migration._verify_client_tls"):
            results = [MagicMock() for _ in range(6)]
            results[0].one.return_value = (
                "postgres", self.target.username, self.target.username,
                "public", 170000,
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
            SimpleNamespace(), None,
            *(SimpleNamespace(ssl_in_use=value) for value in (None, 1, "true")),
        ):
            with self.subTest(pgconn=pgconn):
                self.connection.connection.driver_connection.pgconn = pgconn
                with self.assertRaisesRegex(MigrationBlocked, "evidence is unavailable"):
                    preflight(self.connection, self.target)
        self.connection.begin.assert_not_called()
        self.connection.execute.assert_not_called()

    def test_unreadable_tls_evidence_blocks_without_exposing_driver_error(self):
        pgconn = MagicMock()
        type(pgconn).ssl_in_use = PropertyMock(
            side_effect=RuntimeError("sensitive connection details")
        )
        self.connection.connection.driver_connection.pgconn = pgconn
        with self.assertRaisesRegex(MigrationBlocked, "evidence is unavailable") as error:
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
            with self.subTest(invalid=invalid):
                with self.assertRaises(MigrationBlocked):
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
        self.assertEqual(
            FOLLOWUP_START_REVISION, "0046_account_rls_remediation"
        )
        self.assertEqual(
            FOLLOWUP_TARGET_REVISION, "0048_track_cover_cache_reader"
        )
        self.assertEqual(
            AUTHORIZATIONS,
            ("0046_account_rls_remediation", "0048_track_cover_cache_reader"),
        )
        with tempfile.TemporaryDirectory(prefix="vervfy-history-test-") as directory:
            root = Path(directory)
            copy_migration_snapshot(
                production_runner.ROOT, root, FOLLOWUP_TARGET_REVISION
            )
            with patch.object(production_runner, "ROOT", root):
                validate_migration_chain(FOLLOWUP_TARGET_REVISION)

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

        for unauthorized in (
            "0045_recording_upload_recovery..0046_account_rls_remediation",
            "0019_track_listens..0046_account_rls_remediation",
            "0044_b2_multi_account_inventory..0046_account_rls_remediation",
            "0045_recording_upload_recovery",
            "0045_recording_upload_recovery..0047_unreviewed",
            "0047_unreviewed",
            "0048_unreviewed",
        ):
            with self.subTest(authorization=unauthorized):
                with patch("sys.stderr", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit):
                        production_runner._parser().parse_args(
                            [
                                *args[:4],
                                unauthorized,
                                *args[5:],
                            ]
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
            with patch.object(production_runner, "ROOT", root):
                with self.assertRaisesRegex(MigrationBlocked, "reviewed linear chain"):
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
            with patch.object(production_runner, "ROOT", root):
                with self.assertRaisesRegex(MigrationBlocked, "reviewed linear chain"):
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
            with patch.object(production_runner, "ROOT", root):
                with self.assertRaisesRegex(MigrationBlocked, "reviewed linear chain"):
                    validate_migration_chain()
