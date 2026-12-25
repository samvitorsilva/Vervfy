import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts.storage_cleanup_worker import CleanupStorageFailure, CleanupWorker


NAMESPACE = uuid.UUID("12345678-1234-4234-8234-123456789abc")
OBJECT = uuid.UUID("abcdefab-cdef-4abc-8def-abcdefabcdef")
TOKEN = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
PATH = f"v2/{NAMESPACE}/nate/audio/{OBJECT}.mp3"


class Result:
    def __init__(self, row=None, scalar=None):
        self.row = row
        self.scalar = scalar

    def one(self):
        return self.row

    def one_or_none(self):
        return self.row

    def scalar_one(self):
        return self.scalar


class FakeSession:
    class Dialect:
        name = "postgresql"

    bind = SimpleNamespace(dialect=Dialect())

    def __init__(self, phase, *, complete=True):
        self.phase = phase
        self.complete = complete
        self.committed = False
        self.closed = False
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def connection(self):
        return object()

    def execute(self, statement, params=None):
        query = str(statement)
        self.queries.append(query)
        if query.startswith("SET LOCAL"):
            return Result()
        if "SELECT current_user" in query:
            return Result(SimpleNamespace(
                current_user="storage_cleanup_worker",
                current_database="postgres",
            ))
        if "cleanup_enabled" in query:
            return Result(scalar=True)
        if "claim_next_cleanup" in query:
            return Result(SimpleNamespace(
                object_id=OBJECT,
                object_path=PATH,
                claim_token=TOKEN,
            ))
        if "complete_cleanup" in query:
            return Result(scalar=self.complete)
        if "retry_cleanup" in query:
            return Result(scalar=self.complete)
        raise AssertionError(f"Unexpected SQL in {self.phase}: {query}")

    def commit(self):
        self.committed = True


class SessionFactory:
    def __init__(self, *sessions):
        self.sessions = list(sessions)
        self.used = []

    def __call__(self):
        session = self.sessions[len(self.used)]
        self.used.append(session)
        return session


class RecordingStorage:
    def __init__(self, claim_session):
        self.claim_session = claim_session
        self.calls = []

    def delete_if_present(self, path):
        assert self.claim_session.committed
        assert self.claim_session.closed
        self.calls.append(path)


def configured_worker(monkeypatch, sessions, storage):
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    binding = SimpleNamespace(
        namespace_id=NAMESPACE,
        environment="production",
        endpoint="https://project.supabase.co",
        bucket="songs",
    )
    monkeypatch.setattr(
        "storage_namespace.ManagedStorageBoundary.validate",
        lambda _boundary, _path: None,
    )
    return CleanupWorker(sessions, binding, storage)


def test_success_commits_claim_before_exact_storage_delete(monkeypatch):
    claim_session = FakeSession("claim")
    complete_session = FakeSession("complete")
    sessions = SessionFactory(claim_session, complete_session)
    storage = RecordingStorage(claim_session)
    worker = configured_worker(monkeypatch, sessions, storage)

    assert worker.run_once() is True

    assert storage.calls == [PATH]
    assert claim_session.committed and claim_session.closed
    assert complete_session.committed and complete_session.closed
    assert any("complete_cleanup" in query for query in complete_session.queries)


def test_provider_failure_is_recorded_with_fenced_retry(monkeypatch):
    claim_session = FakeSession("claim")
    retry_session = FakeSession("retry")
    sessions = SessionFactory(claim_session, retry_session)

    class FailingStorage(RecordingStorage):
        def delete_if_present(self, path):
            super().delete_if_present(path)
            raise CleanupStorageFailure("storage_timeout")

    storage = FailingStorage(claim_session)
    worker = configured_worker(monkeypatch, sessions, storage)

    assert worker.run_once() is True

    retry_query = next(q for q in retry_session.queries if "retry_cleanup" in q)
    assert "complete_cleanup" not in retry_query
    assert retry_session.committed and retry_session.closed


def test_stale_completion_lease_never_reports_success(monkeypatch):
    claim_session = FakeSession("claim")
    stale_session = FakeSession("complete", complete=False)
    sessions = SessionFactory(claim_session, stale_session)
    storage = RecordingStorage(claim_session)
    worker = configured_worker(monkeypatch, sessions, storage)

    assert worker.run_once() is False
    assert storage.calls == [PATH]
    assert stale_session.committed and stale_session.closed
