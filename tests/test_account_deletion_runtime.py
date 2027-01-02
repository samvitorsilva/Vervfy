import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from account_deletion_runtime import AccountDeletionRuntime


class Resource:
    def __init__(self):
        self.disposed = False
        self.closed = False

    def dispose(self):
        self.disposed = True

    def close(self):
        self.closed = True


class B2Worker:
    def __init__(self):
        self.stopped = threading.Event()

    def run_forever(self, _poll_seconds, stop_event):
        stop_event.wait()
        self.stopped.set()


class SupabaseWorker:
    def __init__(self):
        self.calls = 0
        self.first_poll = threading.Event()

    def run_once(self):
        self.calls += 1
        self.first_poll.set()
        return False


def _enable_supabase(monkeypatch):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")


def test_runtime_starts_with_all_processors_disabled(monkeypatch):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")

    runtime = AccountDeletionRuntime()
    runtime.start()
    assert runtime._workers == []
    assert runtime._threads == []
    runtime.stop()


def test_runtime_builds_all_workers_before_starting_threads(monkeypatch):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "1")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    b2_engine, b2_client = Resource(), Resource()
    b2_worker = B2Worker()
    config = SimpleNamespace(poll_seconds=1)

    with (
        patch(
            "b2_deletion_worker.build_worker",
            return_value=(b2_worker, b2_engine, b2_client, config),
        ),
        patch(
            "scripts.storage_cleanup_worker.build_worker",
            side_effect=RuntimeError("invalid Supabase worker configuration"),
        ),
    ):
        runtime = AccountDeletionRuntime()
        with pytest.raises(RuntimeError, match="invalid Supabase"):
            runtime.start()

    assert not b2_worker.stopped.is_set()
    assert b2_engine.disposed
    assert b2_client.closed
    assert runtime._threads == []


def test_runtime_stops_and_disposes_both_workers(monkeypatch):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "1")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    b2_engine, b2_client = Resource(), Resource()
    supabase_engine = Resource()
    b2_worker = B2Worker()
    supabase_worker = SupabaseWorker()
    config = SimpleNamespace(poll_seconds=1)

    with (
        patch(
            "b2_deletion_worker.build_worker",
            return_value=(b2_worker, b2_engine, b2_client, config),
        ),
        patch(
            "scripts.storage_cleanup_worker.build_worker",
            return_value=(supabase_worker, supabase_engine, 1),
        ),
    ):
        runtime = AccountDeletionRuntime()
        runtime.start()
        assert supabase_worker.first_poll.wait(timeout=1)
        runtime.stop()

    assert b2_worker.stopped.is_set()
    assert b2_engine.disposed and b2_client.closed
    assert supabase_engine.disposed
    assert supabase_worker.calls >= 1


def test_supabase_runtime_recovers_from_poll_failure(monkeypatch, caplog):
    _enable_supabase(monkeypatch)
    supabase_engine = Resource()
    second_poll = threading.Event()

    class RecoveringWorker:
        def __init__(self):
            self.calls = 0

        def run_once(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("synthetic poll failure")
            second_poll.set()
            return False

    worker = RecoveringWorker()
    with patch(
        "scripts.storage_cleanup_worker.build_worker",
        return_value=(worker, supabase_engine, 0.01),
    ):
        runtime = AccountDeletionRuntime()
        with caplog.at_level("INFO", logger="vervfy.account_deletion_runtime"):
            runtime.start()
            assert second_poll.wait(timeout=1)
            runtime.stop()

    assert worker.calls >= 2
    assert supabase_engine.disposed
    assert "Supabase storage cleanup iteration failed (RuntimeError)" in caplog.text
    assert "Supabase storage cleanup worker database poll succeeded" in caplog.text


def test_runtime_requires_successful_preflight_before_starting_enabled_worker(monkeypatch):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "1")
    monkeypatch.setenv("VERVFY_B2_DELETION_DB_PREFLIGHT", "1")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    worker = B2Worker()
    engine, client = Resource(), Resource()
    config = SimpleNamespace(poll_seconds=1)
    calls = []

    def db_preflight():
        calls.append("database")

    def b2_preflight():
        calls.append("credentials")

    with (
        patch("b2_deletion_worker.check_database_connection", side_effect=db_preflight),
        patch("b2_deletion_worker.check_b2_credentials", side_effect=b2_preflight),
        patch("b2_deletion_worker.build_worker", return_value=(worker, engine, client, config)),
    ):
        runtime = AccountDeletionRuntime()
        runtime.start()
        runtime.stop()

    assert calls == ["database", "credentials"]
    assert worker.stopped.is_set()
    assert engine.disposed and client.closed


def test_runtime_does_not_start_worker_when_enabled_preflight_fails(monkeypatch):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "1")
    monkeypatch.setenv("VERVFY_B2_DELETION_DB_PREFLIGHT", "1")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    with (
        patch("b2_deletion_worker.check_database_connection", side_effect=RuntimeError("db failed")),
        patch("b2_deletion_worker.check_b2_credentials"),
        patch("b2_deletion_worker.build_worker") as build,
    ):
        runtime = AccountDeletionRuntime()
        with pytest.raises(RuntimeError, match="startup preflight failed"):
            runtime.start()
    build.assert_not_called()
    assert runtime._threads == []


def test_runtime_runs_supabase_read_only_preflight_without_starting_worker(monkeypatch, caplog):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PREFLIGHT", "1")

    calls = []
    with patch(
        "scripts.storage_cleanup_worker.preflight_configuration",
        side_effect=lambda: calls.append("preflight") or {
            "read_only": True,
            "cleanup_gate_off": True,
        },
    ):
        runtime = AccountDeletionRuntime()
        with caplog.at_level("INFO", logger="vervfy.account_deletion_runtime"):
            runtime.start()
            runtime.stop()

    assert calls == ["preflight"]
    assert runtime._workers == []
    assert runtime._threads == []
    assert "Supabase cleanup read-only preflight passed" in caplog.text


def test_runtime_logs_supabase_preflight_failure_without_enabling_cleanup(monkeypatch, caplog):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PREFLIGHT", "1")

    with patch(
        "scripts.storage_cleanup_worker.preflight_configuration",
        side_effect=RuntimeError("synthetic preflight failure"),
    ):
        runtime = AccountDeletionRuntime()
        with caplog.at_level("WARNING", logger="vervfy.account_deletion_runtime"):
            runtime.start()
            runtime.stop()

    assert runtime._workers == []
    assert runtime._threads == []
    assert "Supabase cleanup read-only preflight FAILED (RuntimeError)" in caplog.text


def test_runtime_logs_stage_for_preflight_exception_type_outside_allowlist(
    monkeypatch, caplog
):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PREFLIGHT", "1")
    failure = RuntimeError(
        "Supabase cleanup preflight stage failed: "
        "worker_permissions (ProgrammingError)"
    )

    with patch(
        "scripts.storage_cleanup_worker.preflight_configuration",
        side_effect=failure,
    ):
        runtime = AccountDeletionRuntime()
        with caplog.at_level("WARNING", logger="vervfy.account_deletion_runtime"):
            runtime.start()
            runtime.stop()

    assert "stage: worker_permissions (ProgrammingError)" in caplog.text
    assert "preflight_unclassified" not in caplog.text


def test_runtime_logs_invalid_supabase_preflight_flag_without_value(
    monkeypatch, caplog, capsys
):
    secret_value = "invalid-preflight-flag-secret-sentinel"
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PREFLIGHT", secret_value)

    runtime = AccountDeletionRuntime()
    with caplog.at_level("WARNING", logger="vervfy.account_deletion_runtime"):
        with pytest.raises(
            RuntimeError,
            match="VERVFY_STORAGE_CLEANUP_PREFLIGHT must be exactly 0 or 1",
        ):
            runtime.start()

    assert (
        "storage_preflight_configuration (RuntimeError)" in caplog.text
    )
    assert secret_value not in caplog.text
    assert secret_value not in capsys.readouterr().out
    assert runtime._threads == []


def test_real_supabase_preflight_failure_logs_through_runtime_without_secrets(
    monkeypatch, caplog, capsys
):
    from sqlalchemy.exc import ProgrammingError

    from scripts import storage_cleanup_worker as worker_module

    class DriverError(Exception):
        sqlstate = "42501"

    class Connection:
        def execute(self, _statement, _params=None):
            raise ProgrammingError(
                "query-secret-sentinel",
                {},
                DriverError("dbapi-password-secret-sentinel"),
            )

    class ConnectionContext:
        def __enter__(self):
            return Connection()

        def __exit__(self, _exc_type, _exc, _traceback):
            return False

    class Engine:
        disposed = False

        def connect(self):
            return ConnectionContext()

        def dispose(self):
            self.disposed = True

    engine = Engine()
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "0")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PREFLIGHT", "1")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY",
        "publishable-key-secret-sentinel",
    )
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "cleanup@example.invalid"
    )
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD",
        "auth-password-secret-sentinel",
    )
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_USER_ID",
        "94c0c975-9420-4ca7-b91f-1629b2e3ac03",
    )
    binding = SimpleNamespace(
        namespace_id=worker_module.PRODUCTION_STORAGE_NAMESPACE_ID,
        environment="production",
        endpoint=f"https://{worker_module.PRODUCTION_PROJECT_REF}.supabase.co",
        bucket="songs",
    )

    with (
        patch.object(
            worker_module,
            "_cleanup_database_url",
            return_value="database-url-secret-sentinel",
        ),
        patch("storage_lifecycle.configured_binding", return_value=binding),
        patch.object(worker_module, "create_engine", return_value=engine),
    ):
        runtime = AccountDeletionRuntime()
        with (
            caplog.at_level(
                "ERROR", logger="vervfy.storage_cleanup_worker"
            ),
            caplog.at_level(
                "WARNING", logger="vervfy.account_deletion_runtime"
            ),
        ):
            runtime.start()
            runtime.stop()

    assert (
        "stage=database_identity exception=ProgrammingError sqlstate=42501"
        in caplog.text
    )
    assert "stage: database_identity (ProgrammingError)" in caplog.text
    assert engine.disposed is True
    assert runtime._workers == []
    assert runtime._threads == []
    assert os.environ["VERVFY_PHYSICAL_STORAGE_CLEANUP"] == "0"
    captured = capsys.readouterr()
    for secret in (
        "query-secret-sentinel",
        "dbapi-password-secret-sentinel",
        "publishable-key-secret-sentinel",
        "auth-password-secret-sentinel",
        "database-url-secret-sentinel",
    ):
        assert secret not in caplog.text
        assert secret not in captured.out



def test_runtime_retains_tracking_until_timed_out_worker_stops(monkeypatch, caplog):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "1")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    release_worker = threading.Event()
    worker_started = threading.Event()
    engine, client = Resource(), Resource()

    class SlowWorker:
        def run_forever(self, _poll_seconds, stop_event):
            worker_started.set()
            release_worker.wait(timeout=5)

    worker = SlowWorker()
    config = SimpleNamespace(poll_seconds=1)
    with patch(
        "b2_deletion_worker.build_worker",
        return_value=(worker, engine, client, config),
    ):
        runtime = AccountDeletionRuntime()
        runtime.start()
        assert worker_started.wait(timeout=1)
        thread = runtime._threads[0]

        original_join = threading.Thread.join

        def immediate_join(target, timeout=None):
            return original_join(target, timeout=0)

        with (
            patch.object(threading.Thread, "join", immediate_join),
            caplog.at_level("ERROR", logger="vervfy.account_deletion_runtime"),
        ):
            runtime.stop()

        assert thread.is_alive()
        assert runtime._started is True
        assert runtime._threads == [thread]
        assert runtime._workers[0]["engine"] is engine
        assert not engine.disposed
        assert not client.closed
        assert "resources retained while workers remain active" in caplog.text

        release_worker.set()
        original_join(thread, timeout=1)
        assert not thread.is_alive()
        runtime.stop()

    assert runtime._threads == []
    assert runtime._workers == []
    assert runtime._started is False
    assert engine.disposed
    assert client.closed


def test_runtime_retains_tracking_when_thread_start_rollback_times_out(monkeypatch, caplog):
    monkeypatch.setenv("VERVFY_B2_DELETION_WORKER_ENABLED", "1")
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    release_worker = threading.Event()
    worker_started = threading.Event()
    b2_engine, b2_client = Resource(), Resource()
    storage_engine = Resource()

    class SlowWorker:
        def run_forever(self, _poll_seconds, _stop_event):
            worker_started.set()
            release_worker.wait(timeout=5)

    class StorageWorker:
        def run_once(self):
            return False

    with (
        patch(
            "b2_deletion_worker.build_worker",
            return_value=(
                SlowWorker(),
                b2_engine,
                b2_client,
                SimpleNamespace(poll_seconds=1),
            ),
        ),
        patch(
            "scripts.storage_cleanup_worker.build_worker",
            return_value=(StorageWorker(), storage_engine, 1),
        ),
    ):
        runtime = AccountDeletionRuntime()
        original_start = threading.Thread.start
        original_join = threading.Thread.join
        start_calls = 0

        def fail_second_start(target):
            nonlocal start_calls
            start_calls += 1
            if start_calls == 2:
                raise RuntimeError("simulated thread start failure")
            return original_start(target)

        def immediate_join(target, timeout=None):
            return original_join(target, timeout=0)

        with (
            patch.object(threading.Thread, "start", fail_second_start),
            patch.object(threading.Thread, "join", immediate_join),
            caplog.at_level("ERROR", logger="vervfy.account_deletion_runtime"),
            pytest.raises(RuntimeError, match="simulated thread start failure"),
        ):
            runtime.start()

        thread = runtime._threads[0]
        assert worker_started.wait(timeout=1)
        assert thread.is_alive()
        assert runtime._started is True
        assert runtime._workers[0]["engine"] is b2_engine
        assert not b2_engine.disposed
        assert not b2_client.closed
        assert "startup rollback exceeded shutdown deadline" in caplog.text

        release_worker.set()
        original_join(thread, timeout=1)
        runtime.stop()

    assert runtime._threads == []
    assert runtime._workers == []
    assert runtime._started is False
    assert b2_engine.disposed
    assert b2_client.closed
    assert storage_engine.disposed
