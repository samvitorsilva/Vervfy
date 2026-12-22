"""Local fixtures and mocked read-only SQL; no live database or provider."""

import hashlib
from unittest.mock import MagicMock

import pytest

from scripts.generate_local_mp3_manifest import (
    database_diagnostic,
    generate_manifest,
    owned_tracks,
)


def track(data, **updates):
    row = {
        "id": hashlib.sha256(data).hexdigest(),
        "storage_path": "legacy/audio",
        "size_bytes": len(data),
        "object_id": None,
        "state": None,
        "digest": None,
        "size": None,
        "content_type": None,
    }
    row.update(updates)
    return row


def test_recursive_matches_exclusions_and_totals(tmp_path):
    (tmp_path / "album").mkdir()
    files = {
        "album/a.MP3": b"match",
        "duplicate.mp3": b"match",
        "ready.mp3": b"ready",
        "held.mp3": b"held",
        "other-account.mp3": b"other",
        "ignore.txt": b"ignored",
    }
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    rows = [
        track(b"match"),
        track(
            b"ready",
            object_id="r",
            state="ready",
            digest=hashlib.sha256(b"ready").hexdigest(),
            size=5,
            content_type="audio/mpeg",
        ),
        track(b"held", object_id="h", state="held"),
    ]
    report = generate_manifest(tmp_path, "a", {r["id"]: r for r in rows})
    assert report["counts"] == {
        "manifest": 1,
        "recovery_manifest": 2,
        "unmatched": 1,
        "already_migrated": 1,
        "needs_reconciliation": 1,
        "duplicates": 1,
        "invalid": 0,
    }
    assert report["manifest_bytes"] == 5
    assert report["recovery_manifest_bytes"] == 10
    assert report["total_bytes"] == 24
    assert report["manifest"][0]["owner"] == "a"
    assert report["unmatched"][0]["file"] == "other-account.mp3"
    assert all((tmp_path / name).read_bytes() == data for name, data in files.items())


def test_unsafe_empty_and_conflicting_sources(tmp_path):
    (tmp_path / "empty.mp3").write_bytes(b"")
    (tmp_path / "link.mp3").symlink_to(tmp_path / "empty.mp3")
    (tmp_path / "wrong.mp3").write_bytes(b"wrong")
    rows = [track(b""), track(b"wrong", size_bytes=999)]
    report = generate_manifest(tmp_path, "a", {r["id"]: r for r in rows})
    assert len(report["invalid"]) == 3
    assert report["manifest"] == []
    with pytest.raises(ValueError):
        generate_manifest(tmp_path, "a'", {})


def test_snapshot_uses_read_only_transaction_account_filter_and_rollback():
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    connection = engine.connect.return_value.__enter__.return_value
    transaction = connection.begin.return_value.__enter__.return_value
    connection.exec_driver_sql.return_value.scalar_one.return_value = "app_runtime"
    connection.execute.return_value.mappings.return_value.all.return_value = []
    assert owned_tracks(engine, "a") == {}
    assert connection.exec_driver_sql.call_args_list[0].args == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
    )
    assert connection.exec_driver_sql.call_args_list[1].args == (
        "SELECT current_user",
    )
    queries = connection.execute.call_args_list
    assert len(queries) == 2
    assert "SELECT set_config('app.current_user_id'" in str(queries[0].args[0])
    assert "WHERE t.user_id=:owner" in str(queries[1].args[0])
    assert "vervfy_b2.get_track_object(t.id)" in str(queries[1].args[0])
    assert all(call.args[1] == {"owner": "a"} for call in queries)
    transaction.rollback.assert_called_once()
    connection.commit.assert_not_called()


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [({"sqlstate": "42501"}, "42501"), ({"pgcode": "42501"}, "42501")],
)
def test_database_diagnostic_supports_psycopg3_and_psycopg2(attributes, expected):
    original = type("DriverError", (Exception,), attributes)(
        "private connection detail"
    )
    wrapped = type("ProgrammingError", (Exception,), {"orig": original})(
        "private statement detail"
    )
    diagnostic = database_diagnostic(wrapped)
    assert "ProgrammingError" in diagnostic
    assert "DriverError" in diagnostic
    assert f"SQLSTATE={expected}" in diagnostic
    assert "private" not in diagnostic
