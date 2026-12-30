"""Tests for the isolated B2 account-deletion worker."""

from __future__ import annotations

import tempfile
import io
from contextlib import redirect_stdout
import threading
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path
from uuid import uuid4

from sqlalchemy.engine import URL

from b2_deletion_worker import (
    B2AccountDeletionWorker,
    WorkerConfigurationError,
    WorkerDisabled,
    check_database_connection,
    check_b2_credentials,
    load_worker_config,
)
from scripts.production_migration import PRODUCTION_PROJECT_REF


def valid_environment(ca_file):
    url = URL.create(
        "postgresql+psycopg",
        username="b2_deletion_worker",
        password="synthetic-secret",
        host=f"db.{PRODUCTION_PROJECT_REF}.supabase.co",
        port=5432,
        database="postgres",
        query={
            "sslmode": "verify-full",
            "sslrootcert": str(ca_file),
        },
    ).render_as_string(hide_password=False)
    return {
        "VERVFY_ENVIRONMENT": "production",
        "VERVFY_B2_DELETION_WORKER_ENABLED": "1",
        "VERVFY_B2_DELETION_CA_FILE": str(ca_file),
        "VERVFY_B2_DELETION_DATABASE_URL": url,
        "VERVFY_B2_DELETION_KEY_ID": "synthetic-key-id",
        "VERVFY_B2_DELETION_APPLICATION_KEY": "synthetic-application-key",
    }


class WorkerConfigTests(unittest.TestCase):

    def test_b2_credential_preflight_accepts_only_exact_scoped_key(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["VERVFY_B2_DELETION_WORKER_ENABLED"] = "1"
            payload = {
                "apiInfo": {
                    "storageApi": {
                        "allowed": {
                            "buckets": [
                                {
                                    "id": "742cde134e212d41a22a0f1a",
                                    "name": "vervfy-aiudio",
                                }
                            ],
                            "namePrefix": "media/",
                            "capabilities": ["listFiles", "deleteFiles"],
                        }
                    }
                }
            }
            response = MagicMock()
            response.status = 200
            response.__enter__.return_value = response
            response.read.return_value = __import__("json").dumps(payload).encode()
            with patch("b2_deletion_worker.urllib.request.urlopen", return_value=response) as request:
                result = check_b2_credentials(env)

        self.assertEqual(result["bucket"], "vervfy-aiudio")
        self.assertEqual(result["prefix"], "media/")
        self.assertEqual(result["capabilities"], ("deleteFiles", "listFiles"))
        self.assertEqual(request.call_args.kwargs["timeout"], 8)
        self.assertNotIn("secret", request.call_args.args[0].headers.get("Authorization", "").lower())

    def test_b2_credential_preflight_rejects_broader_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["VERVFY_B2_DELETION_WORKER_ENABLED"] = "0"
            payload = {
                "allowed": {
                    "bucketId": "742cde134e212d41a22a0f1a",
                    "bucketName": "vervfy-aiudio",
                    "prefix": "media/",
                    "name": "vervfy-account-deletion",
                    "capabilities": ["listFiles", "deleteFiles", "writeFiles"],
                }
            }
            response = MagicMock()
            response.status = 200
            response.__enter__.return_value = response
            response.read.return_value = __import__("json").dumps(payload).encode()
            with patch("b2_deletion_worker.urllib.request.urlopen", return_value=response):
                with self.assertRaises(WorkerConfigurationError):
                    check_b2_credentials(env)

    def test_database_preflight_checks_identity_without_enabling_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["VERVFY_B2_DELETION_WORKER_ENABLED"] = "0"
            fake_engine = MagicMock()
            fake_connection = fake_engine.connect.return_value.__enter__.return_value
            fake_connection.execute.return_value.one.return_value = (
                "b2_deletion_worker", "b2_deletion_worker", "postgres"
            )
            with patch("b2_deletion_worker.create_engine", return_value=fake_engine):
                identity = check_database_connection(env)

        self.assertEqual(
            identity, ("b2_deletion_worker", "b2_deletion_worker", "postgres")
        )
        self.assertEqual(fake_connection.execute.call_count, 1)
        statement = str(fake_connection.execute.call_args.args[0])
        self.assertIn("session_user,current_user,current_database()", statement)
        self.assertNotIn("account_deletion_gate", statement)
        fake_engine.dispose.assert_called_once_with()

    def test_database_preflight_checks_identity_when_worker_is_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["VERVFY_B2_DELETION_WORKER_ENABLED"] = "1"
            fake_engine = MagicMock()
            fake_connection = fake_engine.connect.return_value.__enter__.return_value
            fake_connection.execute.return_value.one.return_value = (
                "b2_deletion_worker", "b2_deletion_worker", "postgres"
            )
            with patch("b2_deletion_worker.create_engine", return_value=fake_engine):
                identity = check_database_connection(env)
        self.assertEqual(
            identity, ("b2_deletion_worker", "b2_deletion_worker", "postgres")
        )
        fake_engine.dispose.assert_called_once_with()

    def test_worker_is_disabled_by_default(self):
        with self.assertRaises(WorkerDisabled):
            load_worker_config({"VERVFY_ENVIRONMENT": "production"})

    def test_accepts_only_dedicated_direct_ssl_worker_database(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            config = load_worker_config(valid_environment(ca_file))
        self.assertEqual(config.database_url.username, "b2_deletion_worker")
        self.assertEqual(config.database_url.host, f"db.{PRODUCTION_PROJECT_REF}.supabase.co")
        self.assertEqual(config.database_url.port, 5432)
        self.assertEqual(config.poll_seconds, 30)
        self.assertEqual(config.batch_size, 1)
        self.assertEqual(config.lease_seconds, 600)

    def test_accepts_allowlisted_session_pooler_with_project_scoped_role(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            pooler_host = "aws-0-us-east-2.pooler.supabase.com"
            env["VERVFY_B2_DELETION_POOLER_HOST"] = pooler_host
            env["VERVFY_B2_DELETION_DATABASE_URL"] = URL.create(
                "postgresql",
                username=f"b2_deletion_worker.{PRODUCTION_PROJECT_REF}",
                password="synthetic-secret",
                host=pooler_host,
                port=5432,
                database="postgres",
                query={
                    "sslmode": "verify-full",
                    "sslrootcert": str(ca_file),
                },
            ).render_as_string(hide_password=False)
            config = load_worker_config(env)
        self.assertEqual(config.database_url.drivername, "postgresql+psycopg")
        self.assertEqual(config.database_url.username, f"b2_deletion_worker.{PRODUCTION_PROJECT_REF}")
        self.assertEqual(config.database_url.host, pooler_host)
        self.assertEqual(config.database_url.port, 5432)

    def test_rejects_unallowlisted_pooler_wrong_role_and_transaction_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            pooler_host = "aws-0-us-east-2.pooler.supabase.com"
            env["VERVFY_B2_DELETION_DATABASE_URL"] = URL.create(
                "postgresql",
                username=f"b2_deletion_worker.{PRODUCTION_PROJECT_REF}",
                password="synthetic-secret",
                host=pooler_host,
                port=5432,
                database="postgres",
                query={
                    "sslmode": "verify-full",
                    "sslrootcert": str(ca_file),
                },
            ).render_as_string(hide_password=False)
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)

            env["VERVFY_B2_DELETION_POOLER_HOST"] = pooler_host
            env["VERVFY_B2_DELETION_DATABASE_URL"] = env[
                "VERVFY_B2_DELETION_DATABASE_URL"
            ].replace(
                f"b2_deletion_worker.{PRODUCTION_PROJECT_REF}",
                "app_runtime." + PRODUCTION_PROJECT_REF,
            )
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)

            env["VERVFY_B2_DELETION_DATABASE_URL"] = env[
                "VERVFY_B2_DELETION_DATABASE_URL"
            ].replace(":5432/", ":6543/")
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)

    def test_rejects_reuse_of_upload_playback_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["VERVFY_B2_KEY_ID"] = env["VERVFY_B2_DELETION_KEY_ID"]
            env["VERVFY_B2_APPLICATION_KEY"] = "different-upload-key"
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)

    def test_rejects_unsafe_postgres_environment_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["PGHOST"] = "unexpected-host"
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)

    def test_rejects_nonproduction_or_invalid_worker_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "root.crt"
            ca_file.write_text("synthetic test CA")
            env = valid_environment(ca_file)
            env["VERVFY_ENVIRONMENT"] = "staging"
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)
            env = valid_environment(ca_file)
            env["VERVFY_B2_DELETION_BATCH_SIZE"] = "2"
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)
            env = valid_environment(ca_file)
            env["VERVFY_B2_DELETION_LEASE_SECONDS"] = "300"
            with self.assertRaises(WorkerConfigurationError):
                load_worker_config(env)


class FakeResult:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def mappings(self):
        return self

    def all(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows, statements):
        self.rows = rows
        self.statements = statements

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params or {}))
        if "claim_account_deletion_items" in str(statement):
            return FakeResult(self.rows)
        return FakeResult()


class FakeBegin:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeEngine:
    def __init__(self, rows=()):
        self.statements = []
        self.connection = FakeConnection(rows, self.statements)

    def begin(self):
        return FakeBegin(self.connection)


class FakeProvider:
    def __init__(self, result=True, error=None):
        self.result = result
        self.error = error
        self.targets = []

    def delete_and_verify(self, target):
        self.targets.append(target)
        if self.error is not None:
            raise self.error
        return self.result


class WorkerProcessingTests(unittest.TestCase):
    def row(self):
        object_id = uuid4()
        return {
            "request_id": uuid4(),
            "owner": "synthetic-user",
            "object_id": object_id,
            "object_key": f"media/{object_id}",
            "provider_version_id": "version-1",
            "size": 1024,
            "digest": "a" * 64,
            "content_type": "audio/mpeg",
            "attempt_count": 1,
            "lease_token": uuid4(),
        }

    def test_success_requires_deleting_verifying_and_done_procedures(self):
        row = self.row()
        engine = FakeEngine([row])
        provider = FakeProvider()
        worker = B2AccountDeletionWorker(engine, provider)
        self.assertEqual(worker.run_once(), 1)
        sql = "\n".join(statement for statement, _ in engine.statements)
        self.assertIn("mark_account_deletion_deleting", sql)
        self.assertIn("mark_account_deletion_verifying", sql)
        self.assertIn("mark_account_deletion_done", sql)
        self.assertEqual(len(provider.targets), 1)
        claim_params = next(
            params for statement, params in engine.statements
            if "claim_account_deletion_items" in statement
        )
        self.assertEqual(claim_params["batch_size"], 1)
        self.assertEqual(claim_params["lease_seconds"], 600)

    def test_worker_rejects_batch_claims_and_short_leases(self):
        with self.assertRaises(ValueError):
            B2AccountDeletionWorker(FakeEngine(), FakeProvider(), batch_size=2)
        with self.assertRaises(ValueError):
            B2AccountDeletionWorker(FakeEngine(), FakeProvider(), lease_seconds=599)

    def test_unknown_provider_exception_is_retried_without_marking_done(self):
        row = self.row()
        engine = FakeEngine([row])
        provider = FakeProvider(error=RuntimeError("unexpected provider state"))
        # Unknown provider exceptions are retried, not falsely marked done.
        worker = B2AccountDeletionWorker(engine, provider)
        self.assertEqual(worker.run_once(), 1)
        sql = "\n".join(statement for statement, _ in engine.statements)
        self.assertIn("retry_account_deletion_item", sql)
        self.assertNotIn("mark_account_deletion_done", sql)

    def test_hold_and_retry_exceptions_never_mark_done(self):
        from b2_deletion_provider import B2DeletionHold, B2DeletionRetry

        for error, expected in (
            (B2DeletionHold("held"), "hold_account_deletion_item"),
            (B2DeletionRetry("retry"), "retry_account_deletion_item"),
        ):
            with self.subTest(error=type(error).__name__):
                row = self.row()
                engine = FakeEngine([row])
                worker = B2AccountDeletionWorker(
                    engine, FakeProvider(error=error)
                )
                self.assertEqual(worker.run_once(), 1)
                sql = "\n".join(statement for statement, _ in engine.statements)
                self.assertIn(expected, sql)
                self.assertNotIn("mark_account_deletion_done", sql)

    def test_hold_persists_and_logs_only_allowlisted_reason_code(self):
        from b2_deletion_provider import B2DeletionHold

        row = self.row()
        engine = FakeEngine([row])
        worker = B2AccountDeletionWorker(
            engine,
            FakeProvider(error=B2DeletionHold(
                "B2 object has a delete marker requiring reconciliation",
                reason_code="unexpected_version",
            )),
        )
        with self.assertLogs("vervfy.b2_deletion_worker", level="WARNING") as captured:
            worker.run_once()
        self.assertIn("reason_code=unexpected_version", captured.output[0])
        self.assertNotIn("delete marker", captured.output[0])
        self.assertNotIn("synthetic-secret", captured.output[0])
        hold_call = next(
            (statement, params) for statement, params in engine.statements
            if "hold_account_deletion_item" in statement
        )
        self.assertIn(":failure_code", hold_call[0])
        self.assertEqual(hold_call[1]["failure_code"], "unexpected_version")
        self.assertNotIn("mark_account_deletion_done", "\n".join(
            statement for statement, _ in engine.statements
        ))

    def test_boundary_diagnostic_is_logged_but_persists_manual_review(self):
        from b2_deletion_provider import B2DeletionHold

        row = self.row()
        engine = FakeEngine([row])
        worker = B2AccountDeletionWorker(
            engine,
            FakeProvider(error=B2DeletionHold(
                "boundary rejected request",
                diagnostic_code="query_scope",
            )),
        )
        with self.assertLogs("vervfy.b2_deletion_worker", level="WARNING") as captured:
            worker.run_once()

        self.assertIn("reason_code=manual_review", captured.output[0])
        self.assertIn("boundary_check=query_scope", captured.output[0])
        self.assertNotIn("boundary rejected request", captured.output[0])
        hold_call = next(
            params for statement, params in engine.statements
            if "hold_account_deletion_item" in statement
        )
        self.assertEqual(hold_call["failure_code"], "manual_review")
        self.assertNotIn("mark_account_deletion_done", "\\n".join(
            statement for statement, _ in engine.statements
        ))

    def test_unknown_hold_reason_falls_back_to_manual_review(self):
        from b2_deletion_provider import B2DeletionHold

        row = self.row()
        engine = FakeEngine([row])
        worker = B2AccountDeletionWorker(
            engine, FakeProvider(error=B2DeletionHold("untrusted", reason_code="not_allowed"))
        )
        worker.run_once()
        hold_call = next(
            params for statement, params in engine.statements
            if "hold_account_deletion_item" in statement
        )
        self.assertEqual(hold_call["failure_code"], "manual_review")

    def test_retry_backoff_is_bounded(self):
        worker = B2AccountDeletionWorker(FakeEngine(), FakeProvider())
        self.assertEqual(worker._retry_seconds(1), 30)
        self.assertEqual(worker._retry_seconds(2), 60)
        self.assertLessEqual(worker._retry_seconds(1000), 3600)

    def test_run_forever_returns_when_lifespan_stop_is_requested(self):
        class CountingWorker(B2AccountDeletionWorker):
            calls = 0

            def run_once(self):
                self.calls += 1
                return 0

        worker = CountingWorker(FakeEngine(), FakeProvider())
        stop_event = threading.Event()
        stop_event.set()

        worker.run_forever(poll_seconds=0.01, stop_event=stop_event)

        self.assertEqual(worker.calls, 0)

    def test_run_forever_rejects_unbounded_poll_configuration(self):
        worker = B2AccountDeletionWorker(FakeEngine(), FakeProvider())
        with self.assertRaises(ValueError):
            worker.run_forever(poll_seconds=0)

    def test_run_forever_reports_first_successful_database_poll(self):
        class OnePollWorker(B2AccountDeletionWorker):
            def __init__(self):
                super().__init__(FakeEngine(), FakeProvider())
                self.stop_event = None

            def run_once(self):
                self.stop_event.set()
                return 0

        worker = OnePollWorker()
        stop_event = threading.Event()
        worker.stop_event = stop_event
        output = io.StringIO()
        with redirect_stdout(output):
            worker.run_forever(poll_seconds=0.01, stop_event=stop_event)

        self.assertEqual(
            output.getvalue().strip(),
            "B2 deletion worker database poll succeeded",
        )


if __name__ == "__main__":
    unittest.main()
