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
