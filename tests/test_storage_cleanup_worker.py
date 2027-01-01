import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts.storage_cleanup_worker import CleanupStorageFailure, CleanupWorker


NAMESPACE = uuid.UUID("12345678-1234-4234-8234-123456789abc")
OBJECT = uuid.UUID("abcdefab-cdef-4abc-8def-abcdefabcdef")
TOKEN = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
PATH = f"v2/{NAMESPACE}/nate/audio/{OBJECT}.mp3"


def test_storage_lifecycle_import_does_not_require_application_database_url():
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, "-c", "import storage_lifecycle"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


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



def test_cleanup_auth_is_prepared_before_claiming_a_lease(monkeypatch):
    claim_session = FakeSession("claim")
    complete_session = FakeSession("complete")
    sessions = SessionFactory(claim_session, complete_session)

    class PreparedStorage(RecordingStorage):
        def __init__(self, claim_session, sessions):
            super().__init__(claim_session)
            self.sessions = sessions
            self.prepared = False

        def prepare(self):
            assert self.sessions.used == []
            self.prepared = True

        def delete_if_present(self, path):
            assert self.prepared
            super().delete_if_present(path)

    storage = PreparedStorage(claim_session, sessions)
    worker = configured_worker(monkeypatch, sessions, storage)

    assert worker.run_once() is True
    assert storage.prepared is True
    assert storage.calls == [PATH]


def test_auth_preparation_failure_does_not_claim_cleanup_job(monkeypatch):
    claim_session = FakeSession("claim")
    sessions = SessionFactory(claim_session)

    class UnavailableStorage(RecordingStorage):
        def prepare(self):
            raise RuntimeError("cleanup auth unavailable")

    storage = UnavailableStorage(claim_session)
    worker = configured_worker(monkeypatch, sessions, storage)

    with pytest.raises(RuntimeError, match="cleanup auth unavailable"):
        worker.run_once()

    assert sessions.used == []
    assert storage.calls == []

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



def _set_database_urls(monkeypatch, worker_url, ca_path):
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://app_runtime:app-secret@db.llxmskxxchpmeavorusj.supabase.co:5432/postgres",
    )
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_DATABASE_URL", worker_url)
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_CA_FILE", str(ca_path))


def test_cleanup_database_url_uses_dedicated_role_and_verified_tls(monkeypatch, tmp_path):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text("test CA bundle")
    _set_database_urls(
        monkeypatch,
        "postgresql://storage_cleanup_worker:cleanup-secret@db.llxmskxxchpmeavorusj.supabase.co:5432/postgres?sslmode=verify-full&sslrootcert="
        + str(ca_path),
        ca_path,
    )

    url = _cleanup_database_url()

    assert url.drivername == "postgresql+psycopg"
    assert url.username == "storage_cleanup_worker"
    assert url.host == "db.llxmskxxchpmeavorusj.supabase.co"
    assert url.database == "postgres"
    assert url.query["sslmode"] == "verify-full"
    assert url.query["gssencmode"] == "disable"
    assert url.query["connect_timeout"] == "5"


@pytest.mark.parametrize(
    "worker_url",
    [
        "postgresql://app_runtime:wrong-role@db.llxmskxxchpmeavorusj.supabase.co:5432/postgres",
        "postgresql://storage_cleanup_worker:wrong-host@other.example:5432/postgres",
        "postgresql://storage_cleanup_worker:wrong-db@db.llxmskxxchpmeavorusj.supabase.co:5432/other",
    ],
)
def test_cleanup_database_url_rejects_wrong_role_or_database(monkeypatch, worker_url, tmp_path):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text("test CA bundle")
    _set_database_urls(monkeypatch, worker_url, ca_path)
    checks = []

    with pytest.raises(
        RuntimeError,
        match="dedicated direct or allowlisted session-pooler production login",
    ):
        _cleanup_database_url(diagnostic=checks.append)
    assert checks == ["database_url_identity"]



def test_cleanup_database_url_reports_safe_configuration_check(monkeypatch):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    monkeypatch.delenv("VERVFY_STORAGE_CLEANUP_DATABASE_URL", raising=False)
    checks = []
    with pytest.raises(RuntimeError, match="VERVFY_STORAGE_CLEANUP_DATABASE_URL"):
        _cleanup_database_url(diagnostic=checks.append)

    assert checks == ["dedicated_database_url_missing"]


def test_cleanup_database_url_accepts_allowlisted_session_pooler(monkeypatch, tmp_path):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text("test CA bundle")
    pooler_host = "aws-0-us-east-005.pooler.supabase.com"
    worker_url = (
        "postgresql://storage_cleanup_worker.llxmskxxchpmeavorusj:cleanup-secret@"
        + pooler_host
        + ":5432/postgres?sslmode=verify-full&sslrootcert="
        + str(ca_path)
    )
    _set_database_urls(monkeypatch, worker_url, ca_path)
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_POOLER_HOST", pooler_host)

    url = _cleanup_database_url()

    assert url.username == "storage_cleanup_worker.llxmskxxchpmeavorusj"
    assert url.host == pooler_host
    assert url.port == 5432
    assert url.query["sslmode"] == "verify-full"
    assert url.query["sslrootcert"] == str(ca_path.resolve())


@pytest.mark.parametrize(
    ("pooler_host", "username"),
    [
        ("other-0-us-east-005.pooler.supabase.com", "storage_cleanup_worker.llxmskxxchpmeavorusj"),
        ("aws-0-us-east-005.pooler.supabase.com", "storage_cleanup_worker"),
    ],
)
def test_cleanup_database_url_rejects_unapproved_pooler_identity(
    monkeypatch, tmp_path, pooler_host, username
):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text("test CA bundle")
    worker_url = (
        f"postgresql://{username}:cleanup-secret@{pooler_host}:5432/postgres?"
        f"sslmode=verify-full&sslrootcert={ca_path}"
    )
    _set_database_urls(monkeypatch, worker_url, ca_path)
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_POOLER_HOST",
        "aws-0-us-east-005.pooler.supabase.com",
    )

    with pytest.raises(RuntimeError, match="dedicated direct or allowlisted session-pooler"):
        _cleanup_database_url()


def test_cleanup_database_url_accepts_equivalent_resolved_ca_path(monkeypatch, tmp_path):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text("test CA bundle")
    alias_path = tmp_path / "alias-ca.pem"
    alias_path.symlink_to(ca_path)
    worker_url = (
        "postgresql://storage_cleanup_worker:cleanup-secret@"
        "db.llxmskxxchpmeavorusj.supabase.co:5432/postgres?"
        "sslmode=verify-full&sslrootcert="
        + str(alias_path)
    )
    _set_database_urls(monkeypatch, worker_url, ca_path)

    url = _cleanup_database_url()

    assert url.query["sslrootcert"] == str(ca_path.resolve())


@pytest.mark.parametrize(
    ("tls_options", "expected_check"),
    [
        ("sslmode=require", "tls_sslmode"),
        ("sslmode=verify-full&sslrootcert=/wrong/ca.pem", "tls_ca_path_mismatch"),
        ("sslmode=verify-full&gssencmode=require", "tls_gssencmode"),
    ],
)
def test_cleanup_database_url_reports_exact_tls_failure(
    monkeypatch, tmp_path, tls_options, expected_check
):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text("test CA bundle")
    if expected_check == "tls_gssencmode":
        tls_options = (
            f"sslmode=verify-full&sslrootcert={ca_path}&gssencmode=require"
        )
    worker_url = (
        "postgresql://storage_cleanup_worker:cleanup-secret@"
        "db.llxmskxxchpmeavorusj.supabase.co:5432/postgres?"
        + tls_options
    )
    _set_database_urls(monkeypatch, worker_url, ca_path)
    checks = []

    with pytest.raises(RuntimeError):
        _cleanup_database_url(diagnostic=checks.append)

    assert checks == [expected_check]


def test_cleanup_database_url_requires_its_own_environment_variable(monkeypatch):
    from scripts.storage_cleanup_worker import _cleanup_database_url

    monkeypatch.delenv("VERVFY_STORAGE_CLEANUP_DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "VERVFY_UPLOAD_WORKER_DATABASE_URL",
        "postgresql://storage_cleanup_worker:secret@db.example:5432/postgres",
    )
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://app_runtime:secret@db.example:5432/postgres",
    )

    with pytest.raises(RuntimeError, match="VERVFY_STORAGE_CLEANUP_DATABASE_URL"):
        _cleanup_database_url()



@pytest.mark.parametrize(
    ("identity", "worker_permissions", "expected_failure"),
    [
        (
            ("storage_cleanup_worker", "storage_cleanup_worker", "postgres"),
            True,
            None,
        ),
        (
            ("unexpected_role", "storage_cleanup_worker", "postgres"),
            True,
            "database_identity",
        ),
        (
            ("storage_cleanup_worker", "storage_cleanup_worker", "postgres"),
            False,
            "worker_permissions",
        ),
    ],
)
def test_read_only_preflight_verifies_prerequisites_without_claiming_jobs(
    monkeypatch, caplog, identity, worker_permissions, expected_failure
):
    from scripts import storage_cleanup_worker as module

    class Connection:
        def execute(self, statement, params=None):
            query = str(statement)
            if "SELECT session_user" in query:
                return SimpleNamespace(one=lambda: identity)
            if "vervfy_storage.claim_next_cleanup" in query:
                return SimpleNamespace(scalar_one=lambda: worker_permissions)
            if "cleanup_enabled" in query:
                return SimpleNamespace(scalar_one=lambda: False)
            raise AssertionError(f"Unexpected preflight SQL: {query}")

    class Engine:
        disposed = False

        def connect(self):
            class Context:
                def __enter__(self):
                    return Connection()

                def __exit__(self, *args):
                    return False
            return Context()

        def dispose(self):
            self.disposed = True

    engine = Engine()
    token_calls = []
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "sb_publishable_test")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "cleanup@example.invalid")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "not-a-real-password")
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_USER_ID",
        "94c0c975-9420-4ca7-b91f-1629b2e3ac03",
    )
    binding = SimpleNamespace(
        namespace_id=module.PRODUCTION_STORAGE_NAMESPACE_ID,
        environment="production",
        endpoint=f"https://{module.PRODUCTION_PROJECT_REF}.supabase.co",
        bucket="songs",
    )
    adapter = SimpleNamespace(
        token_provider=SimpleNamespace(
            get_access_token=lambda: token_calls.append("validated")
        )
    )

    with (
        patch.object(module, "_cleanup_database_url", return_value="postgresql://unused"),
        patch("storage_lifecycle.configured_binding", return_value=binding),
        patch.object(module, "create_engine", return_value=engine),
        patch(
            "storage_lifecycle.SupabaseStorageDeletionAdapter",
            return_value=adapter,
        ),
    ):
        if expected_failure:
            with caplog.at_level("ERROR", logger="vervfy.storage_cleanup_worker"):
                with pytest.raises(RuntimeError, match=expected_failure):
                    module.preflight_configuration()
            assert (
                f"stage={expected_failure} exception=RuntimeError"
                in caplog.text
            )
        else:
            result = module.preflight_configuration()

    if expected_failure:
        assert engine.disposed is True
        assert token_calls == []
        return
    assert result == {
        "database_identity_verified": True,
        "cleanup_gate_off": True,
        "worker_permissions_verified": True,
        "auth_identity_verified": True,
        "read_only": True,
    }
    assert token_calls == ["validated"]
    assert engine.disposed is True


def test_read_only_preflight_refuses_when_cleanup_flag_is_enabled(monkeypatch):
    from scripts import storage_cleanup_worker as module

    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    with patch.object(module, "create_engine") as create_engine:
        with pytest.raises(RuntimeError, match="safety_configuration"):
            module.preflight_configuration()
    create_engine.assert_not_called()


def test_read_only_preflight_refuses_when_database_gate_is_enabled(monkeypatch):
    from scripts import storage_cleanup_worker as module

    class Connection:
        def execute(self, statement, params=None):
            query = str(statement)
            if "SELECT session_user" in query:
                return SimpleNamespace(one=lambda: (
                    "storage_cleanup_worker", "storage_cleanup_worker", "postgres"
                ))
            if "cleanup_enabled" in query:
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError("ACL query must not run after enabled gate")

    class Engine:
        disposed = False

        def connect(self):
            class Context:
                def __enter__(self):
                    return Connection()

                def __exit__(self, *args):
                    return False
            return Context()

        def dispose(self):
            self.disposed = True

    engine = Engine()
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "sb_publishable_test")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "cleanup@example.invalid")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "not-a-real-password")
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_USER_ID",
        "94c0c975-9420-4ca7-b91f-1629b2e3ac03",
    )
    binding = SimpleNamespace(
        namespace_id=module.PRODUCTION_STORAGE_NAMESPACE_ID,
        environment="production",
        endpoint=f"https://{module.PRODUCTION_PROJECT_REF}.supabase.co",
        bucket="songs",
    )
    with (
        patch.object(module, "_cleanup_database_url", return_value="postgresql://unused"),
        patch("storage_lifecycle.configured_binding", return_value=binding),
        patch.object(module, "create_engine", return_value=engine),
    ):
        with pytest.raises(RuntimeError, match="cleanup_gate"):
            module.preflight_configuration()
    assert engine.disposed is True


def test_read_only_preflight_rejects_invalid_production_binding(monkeypatch):
    from scripts import storage_cleanup_worker as module

    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "sb_publishable_test")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "cleanup@example.invalid")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "not-a-real-password")
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_USER_ID",
        "94c0c975-9420-4ca7-b91f-1629b2e3ac03",
    )
    invalid_binding = SimpleNamespace(
        namespace_id=module.PRODUCTION_STORAGE_NAMESPACE_ID,
        environment="production",
        endpoint="https://wrong-project.supabase.co",
        bucket="songs",
    )
    with (
        patch.object(module, "_cleanup_database_url", return_value="unused"),
        patch("storage_lifecycle.configured_binding", return_value=invalid_binding),
        patch.object(module, "create_engine") as create_engine,
    ):
        with pytest.raises(RuntimeError, match="storage_binding"):
            module.preflight_configuration()
    create_engine.assert_not_called()


@pytest.mark.parametrize(
    ("gate_enabled", "worker_permissions", "expected_error", "query_count"),
    [
        (True, False, "worker database permissions", 3),
        (False, True, "gate must be installed and enabled", 2),
    ],
)
def test_worker_startup_checks_only_its_own_database_permissions(
    monkeypatch, gate_enabled, worker_permissions, expected_error, query_count
):
    from scripts import storage_cleanup_worker as module

    class Connection:
        def __init__(self):
            self.queries = []

        def execute(self, statement, params=None):
            query = str(statement)
            self.queries.append(query)
            if "SELECT session_user" in query:
                return SimpleNamespace(one=lambda: (
                    "storage_cleanup_worker",
                    "storage_cleanup_worker",
                    "postgres",
                ))
            if "vervfy_storage.claim_next_cleanup" in query:
                return SimpleNamespace(scalar_one=lambda: worker_permissions)
            if "cleanup_enabled" in query:
                return SimpleNamespace(scalar_one=lambda: gate_enabled)
            raise AssertionError(f"Unexpected startup SQL: {query}")

    connection = Connection()

    class Engine:
        disposed = False

        def connect(self):
            class Context:
                def __enter__(self):
                    return connection

                def __exit__(self, *args):
                    return False
            return Context()

        def dispose(self):
            self.disposed = True

    engine = Engine()
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "1")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "sb_publishable_test")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "cleanup@example.invalid")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "not-a-real-password")
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_USER_ID",
        "94c0c975-9420-4ca7-b91f-1629b2e3ac03",
    )
    binding = SimpleNamespace(
        namespace_id=module.PRODUCTION_STORAGE_NAMESPACE_ID,
        environment="production",
        endpoint=f"https://{module.PRODUCTION_PROJECT_REF}.supabase.co",
        bucket="songs",
    )
    with (
        patch.object(module, "_cleanup_database_url", return_value="unused"),
        patch("storage_lifecycle.configured_binding", return_value=binding),
        patch.object(module, "create_engine", return_value=engine),
    ):
        with pytest.raises(RuntimeError, match=expected_error):
            module.build_worker()

    assert engine.disposed
    assert len(connection.queries) == query_count
    assert all(
        "storage.objects" not in query and "pg_policies" not in query
        for query in connection.queries
    )


def test_preflight_logs_blocked_pg_variable_name_without_its_value(monkeypatch, caplog):
    from scripts import storage_cleanup_worker as module

    secret_value = "do-not-log-this-postgres-host"
    monkeypatch.setenv("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0")
    monkeypatch.setenv("VERVFY_ENVIRONMENT", "production")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY", "sb_publishable_test")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_EMAIL", "cleanup@example.invalid")
    monkeypatch.setenv("VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD", "not-a-real-password")
    monkeypatch.setenv(
        "VERVFY_STORAGE_CLEANUP_AUTH_USER_ID",
        "94c0c975-9420-4ca7-b91f-1629b2e3ac03",
    )
    monkeypatch.setenv("PGHOST", secret_value)

    with pytest.raises(RuntimeError, match="database_configuration"):
        module.preflight_configuration()

    assert "PGHOST" in caplog.text
    assert secret_value not in caplog.text
    assert "VERVFY_STORAGE_CLEANUP_DATABASE_URL" not in caplog.text


def test_read_only_preflight_logs_early_failure_stage_without_values(monkeypatch, caplog):
    from scripts import storage_cleanup_worker as module

    with caplog.at_level("ERROR", logger="vervfy.storage_cleanup_worker"):
        with pytest.raises(RuntimeError, match="environment_configuration"):
            module.preflight_configuration(
                {
                    "VERVFY_PHYSICAL_STORAGE_CLEANUP": "0",
                    "VERVFY_ENVIRONMENT": "staging",
                }
            )

    assert "stage=environment_configuration" in caplog.text
    assert "exception=RuntimeError" in caplog.text
    assert "sqlstate=unavailable" in caplog.text


@pytest.mark.parametrize(
    ("state_attribute", "state"),
    [("sqlstate", "42501"), ("pgcode", "42601")],
)
def test_preflight_stage_logs_unallowlisted_dbapi_error_safely(
    caplog, state_attribute, state
):
    from sqlalchemy.exc import ProgrammingError

    from scripts import storage_cleanup_worker as module

    class DriverError(Exception):
        pass

    driver_error = DriverError("dsn-and-password-sentinel")
    setattr(driver_error, state_attribute, state)
    error = ProgrammingError("SELECT private_setting", {}, driver_error)

    def fail():
        raise error

    with caplog.at_level("ERROR", logger="vervfy.storage_cleanup_worker"):
        with pytest.raises(
            RuntimeError,
            match=r"worker_permissions \(ProgrammingError\)",
        ):
            module._preflight_stage("worker_permissions", fail)

    assert "stage=worker_permissions" in caplog.text
    assert "exception=ProgrammingError" in caplog.text
    assert f"sqlstate={state}" in caplog.text
    assert "dsn-and-password-sentinel" not in caplog.text
    assert "private_setting" not in caplog.text


@pytest.mark.parametrize(
    "name",
    [
        "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER",
        "PGPASSWORD", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE",
        "PGSSLMODE", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY",
        "PGSSLCRL", "PGSSLCRLDIR", "PGTARGETSESSIONATTRS",
    ],
)
def test_blocked_pg_environment_diagnostic_returns_names_only(name):
    from scripts.storage_cleanup_worker import _blocked_pg_environment_names

    assert _blocked_pg_environment_names({name: "private-value"}) == (name,)
