#!/usr/bin/env python3
"""Report original local MP3 matches using an explicitly configured read-only DB."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

import sqlalchemy as sa

MAX_BYTES = 64 * 1024 * 1024


def database_diagnostic(exc):
    """Return driver-neutral, non-sensitive PostgreSQL failure details."""
    original = getattr(exc, "orig", None)
    if original is None:
        original = exc
    sqlstate = (
        getattr(original, "sqlstate", None)
        or getattr(original, "pgcode", None)
        or getattr(getattr(original, "diag", None), "sqlstate", None)
    )
    driver_error = type(original).__name__
    return (
        f"{type(exc).__name__}; DBAPI={driver_error}; SQLSTATE={sqlstate or 'unknown'}"
    )


def owned_tracks(engine, owner):
    """Read one consistent account snapshot; always roll back the transaction."""
    if engine.dialect.name != "postgresql":
        raise ValueError("PostgreSQL required")
    with engine.connect() as connection, connection.begin() as transaction:
        connection.exec_driver_sql(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        )
        role = connection.exec_driver_sql("SELECT current_user").scalar_one()
        if role != "app_runtime":
            raise ValueError("Tenant-scoped app_runtime database role required")
        connection.execute(
            sa.text("SELECT set_config('app.current_user_id',:owner,true)"),
            {"owner": owner},
        )
        rows = (
            connection.execute(
                sa.text("""
                    SELECT t.id, t.storage_path, t.size_bytes,
                           b.id AS object_id, b.state, b.digest,
                           b.size, b.content_type
                    FROM public.tracks t
                    LEFT JOIN LATERAL vervfy_b2.get_track_object(t.id) b ON true
                    WHERE t.user_id=:owner
                    ORDER BY t.id
                """),
                {"owner": owner},
            )
            .mappings()
            .all()
        )
        result = {row["id"]: dict(row) for row in rows}
        transaction.rollback()
    return result


def generate_manifest(root, owner, tracks):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", owner):
        raise ValueError("Invalid owner")
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Source root must be a directory")
    report = {
        key: []
        for key in (
            "manifest",
            "recovery_manifest",
            "unmatched",
            "already_migrated",
            "needs_reconciliation",
            "duplicates",
            "invalid",
        )
    }
    report.update(
        owner=owner,
        source_root=str(root),
        total_bytes=0,
        manifest_bytes=0,
        recovery_manifest_bytes=0,
    )
    seen = set()

    def walk_error(error):
        raise error  # Never silently report an incomplete directory scan.

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        dirs[:] = sorted(d for d in dirs if not Path(directory, d).is_symlink())
        for name in sorted(files):
            path = Path(directory, name)
            if path.suffix.lower() != ".mp3":
                continue
            relative = path.relative_to(root).as_posix()
            entry = {"file": relative}
            try:
                if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
                    raise ValueError("not_regular_file")
                if not path.resolve(strict=True).is_relative_to(root):
                    raise ValueError("outside_source_root")
                digest = hashlib.sha256()
                size = 0
                with path.open("rb") as source:
                    before = os.fstat(source.fileno())
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                    after = os.fstat(source.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ) or size != after.st_size:
                    raise ValueError("file_changed_during_scan")
            except (OSError, ValueError):
                report["invalid"].append(
                    dict(entry, reason="unreadable_or_unsafe_source")
                )
                continue
            track_id = digest.hexdigest()
            entry.update(track_id=track_id, size_bytes=size)
            report["total_bytes"] += size
            track = tracks.get(track_id)
            if not track:
                report["unmatched"].append(entry)
            elif track_id in seen:
                report["duplicates"].append(entry)
            elif track["object_id"] is not None:
                seen.add(track_id)
                ready = (
                    track["state"] == "ready"
                    and track["digest"] == track_id
                    and track["size"] == size
                    and track["content_type"] == "audio/mpeg"
                )
                if ready:
                    report["already_migrated"].append(entry)
                    if track["storage_path"] and track["size_bytes"] in (0, size):
                        report["recovery_manifest"].append(
                            {"owner": owner, "track_id": track_id, "file": relative}
                        )
                        report["recovery_manifest_bytes"] += size
                    else:
                        report["invalid"].append(
                            dict(entry, reason="ineligible_track_or_size")
                        )
                else:
                    report["needs_reconciliation"].append(entry)
            elif (
                not 0 < size <= MAX_BYTES
                or not track["storage_path"]
                or track["size_bytes"] not in (0, size)
            ):
                report["invalid"].append(dict(entry, reason="ineligible_track_or_size"))
            else:
                seen.add(track_id)
                matched = {"owner": owner, "track_id": track_id, "file": relative}
                report["manifest"].append(matched)
                report["recovery_manifest"].append(matched)
                report["manifest_bytes"] += size
                report["recovery_manifest_bytes"] += size
    report["counts"] = {
        key: len(value) for key, value in report.items() if isinstance(value, list)
    }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--owner", required=True)
    args = parser.parse_args(argv)
    engine = None
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", args.owner):
            raise ValueError("Invalid owner")
        engine = sa.create_engine(os.environ["LOCAL_MP3_MIGRATION_DATABASE_URL"])
        report = generate_manifest(
            args.source_root, args.owner, owned_tracks(engine, args.owner)
        )
        print(json.dumps(report, indent=2))
        return int(bool(report["invalid"] or report["needs_reconciliation"]))
    except (KeyError, ValueError, OSError, sa.exc.SQLAlchemyError) as exc:
        detail = (
            database_diagnostic(exc)
            if isinstance(exc, sa.exc.SQLAlchemyError)
            else type(exc).__name__
        )
        print(f"Manifest failed: {detail}", file=sys.stderr)
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
