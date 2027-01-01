from __future__ import annotations

import logging
from types import SimpleNamespace

from sqlalchemy.exc import ProgrammingError

from scripts.storage_cleanup_worker import (
    PRODUCTION_PROJECT_REF,
    PRODUCTION_STORAGE_NAMESPACE_ID,
)
from scripts.storage_cleanup_preflight_probe import run_probe


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class FakeConnection:
    def __init__(self, engine):
        self.engine = engine
        self.closed = False
        self.read_only = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def exec_driver_sql(self, statement):
        assert statement == "SET TRANSACTION READ ONLY"
        self.read_only = True

    def execute(self, statement, params=None):
        assert self.read_only
        self.engine.statements.append(str(statement))
        index = len(self.engine.statements) - 1
        if index == self.engine.error_at:
            raise self.engine.error
        return FakeResult(self.engine.values[index])


class FakeEngine:
    def __init__(self, values, *, error_at=None, error=None):
        self.values = values
        self.error_at = error_at
        self.error = error
        self.statements = []
        self.connections = []
        self.disposed = False

    def connect(self):
        connection = FakeConnection(self)
        self.connections.append(connection)
        return connection

    def dispose(self):
        self.disposed = True


def fake_values():
    return [
        True,  # worker_database_identity
        True,  # cleanup_gate_closed
        True,  # worker_database_permissions
    ]


def invoke_probe(engine, caplog, *, env=None):
    caplog.set_level(logging.INFO, logger="vervfy.storage_cleanup_preflight_probe")
    return run_probe(
        {"VERVFY_PHYSICAL_STORAGE_CLEANUP": "0"} if env is None else env,
        engine_factory=lambda *_args, **_kwargs: engine,
        url_factory=lambda _env: object(),
        binding_factory=lambda: SimpleNamespace(
            namespace_id=PRODUCTION_STORAGE_NAMESPACE_ID,
            environment="production",
            endpoint=f"https://{PRODUCTION_PROJECT_REF}.supabase.co",
            bucket="songs",
        ),
    )


def test_runs_each_probe_on_its_own_read_only_connection(caplog):
    engine = FakeEngine(fake_values())

    assert invoke_probe(engine, caplog) == 0

    assert len(engine.connections) == 3
    assert all(connection.closed and connection.read_only for connection in engine.connections)
    assert engine.disposed
    assert all(statement.lstrip().startswith("SELECT") for statement in engine.statements)
    assert all(
        "storage.objects" not in statement and "pg_policies" not in statement
        for statement in engine.statements
    )
    assert all("probe=" in line and "status=success" in line for line in caplog.text.splitlines())
    assert "namespace-id" not in caplog.text
    assert "project.invalid" not in caplog.text


def test_worker_permission_exception_is_sanitized(caplog):
    original = RuntimeError("secret connection string and query parameters")
    original.diag = SimpleNamespace(sqlstate="42501")
    database_error = ProgrammingError("sensitive SQL", {}, original, False)
    engine = FakeEngine(fake_values(), error_at=2, error=database_error)

    assert invoke_probe(engine, caplog) == 1

    assert len(engine.connections) == 3
    assert "probe=worker_database_permissions status=failure" in caplog.text
    assert "exception=ProgrammingError sqlstate=42501" in caplog.text
    assert "secret connection string" not in caplog.text
    assert "sensitive SQL" not in caplog.text


def test_refuses_to_connect_when_physical_cleanup_is_not_disabled(caplog):
    engine = FakeEngine(fake_values())

    result = invoke_probe(
        engine,
        caplog,
        env={"VERVFY_PHYSICAL_STORAGE_CLEANUP": "1"},
    )

    assert result == 1
    assert not engine.connections
    assert "probe=physical_cleanup_disabled status=failure" in caplog.text
    assert "exception=RuntimeError sqlstate=none" in caplog.text


def test_identity_mismatch_stops_before_permission_probes(caplog):
    engine = FakeEngine([False])

    assert invoke_probe(engine, caplog) == 1

    assert len(engine.connections) == 1
    assert "probe=worker_database_identity status=failure" in caplog.text
    assert "cleanup_gate_closed" not in caplog.text


def test_missing_worker_permissions_fails_after_closed_gate(caplog):
    engine = FakeEngine([True, True, False])

    assert invoke_probe(engine, caplog) == 1

    assert len(engine.connections) == 3
    assert engine.disposed
    assert "probe=worker_database_permissions status=failure" in caplog.text


def test_invalid_production_binding_fails_before_connecting(caplog):
    engine = FakeEngine(fake_values())
    caplog.set_level(logging.INFO, logger="vervfy.storage_cleanup_preflight_probe")

    result = run_probe(
        {"VERVFY_PHYSICAL_STORAGE_CLEANUP": "0"},
        engine_factory=lambda *_args, **_kwargs: engine,
        url_factory=lambda _env: object(),
        binding_factory=lambda: SimpleNamespace(
            namespace_id=PRODUCTION_STORAGE_NAMESPACE_ID,
            environment="production",
            endpoint="https://wrong-project.supabase.co",
            bucket="songs",
        ),
    )

    assert result == 1
    assert not engine.connections
    assert "probe=storage_binding status=failure" in caplog.text


def test_open_cleanup_gate_stops_before_worker_permission_check(caplog):
    engine = FakeEngine([True, False])

    assert invoke_probe(engine, caplog) == 1

    assert len(engine.connections) == 2
    assert all(connection.closed and connection.read_only for connection in engine.connections)
    assert "probe=cleanup_gate_closed status=failure" in caplog.text
    assert "worker_database_permissions" not in caplog.text
    assert len(engine.statements) == 2


def test_cleanup_gate_exception_is_sanitized_and_stops_before_permissions(caplog):
    original = RuntimeError(
        "postgresql://worker:secret-password@example.invalid/db token=private-token"
    )
    original.diag = SimpleNamespace(sqlstate="42501")
    database_error = ProgrammingError("sensitive gate SQL", {}, original, False)
    engine = FakeEngine(fake_values(), error_at=1, error=database_error)

    assert invoke_probe(engine, caplog) == 1

    assert len(engine.connections) == 2
    assert all(connection.closed and connection.read_only for connection in engine.connections)
    assert len(engine.statements) == 2
    assert "probe=cleanup_gate_closed status=failure" in caplog.text
    assert "exception=ProgrammingError sqlstate=42501" in caplog.text
    assert "worker_database_permissions" not in caplog.text
    assert "secret-password" not in caplog.text
    assert "example.invalid" not in caplog.text
    assert "private-token" not in caplog.text
    assert "sensitive gate SQL" not in caplog.text
