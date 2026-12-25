import pytest

from scripts.storage_cleanup_worker import CleanupWorker


class NeverDeleteStorage:
    def __init__(self):
        self.calls = []

    def delete_if_present(self, path):
        self.calls.append(path)


def test_run_once_never_claims_or_deletes(monkeypatch):
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    storage = NeverDeleteStorage()

    worker = CleanupWorker(
        sessions=object(),
        binding=object(),
        storage=storage,
    )

    with pytest.raises(
        RuntimeError,
        match="Physical storage cleanup is disabled",
    ):
        worker.run_once()

    assert storage.calls == []



class DisabledGateSession:
    class Dialect:
        name = "postgresql"

    bind = type("Bind", (), {"dialect": Dialect()})()

    def __init__(self):
        self.queries = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, statement, params=None):
        query = str(statement)
        self.queries.append(query)
        if query.startswith("SET LOCAL"):
            return None
        if "SELECT current_user" in query:
            return type(
                "Result",
                (),
                {
                    "one": lambda self: type(
                        "Identity",
                        (),
                        {
                            "current_user": "storage_cleanup_worker",
                            "current_database": "postgres",
                        },
                    )(),
                },
            )()
        if "cleanup_enabled" in query:
            return type("Result", (), {"scalar_one": lambda self: False})()
        raise AssertionError("Worker attempted an unexpected database operation")

    def commit(self):
        self.committed = True


def test_closed_database_gate_prevents_claim_and_storage_io(monkeypatch):
    import uuid
    from types import SimpleNamespace

    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    session = DisabledGateSession()
    storage = NeverDeleteStorage()
    binding = SimpleNamespace(
        namespace_id=uuid.uuid4(),
        environment="production",
        endpoint="https://example.supabase.co",
        bucket="songs",
    )

    worker = CleanupWorker(
        sessions=lambda: session,
        binding=binding,
        storage=storage,
    )

    with pytest.raises(RuntimeError, match="not explicitly enabled"):
        worker.run_once()

    assert not any("claim_next_cleanup" in query for query in session.queries)
    assert storage.calls == []
    assert session.committed is False
