#!/usr/bin/env python3
"""Recover missing B2 audio and embedded covers from original local MP3s.

No application configuration is imported. Connections are explicitly injected;
CLI credentials use dedicated recovery variables, never application defaults.
No Supabase Storage endpoint is called.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from io import BytesIO
from pathlib import Path

import sqlalchemy as sa
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from b2_storage import (
    MAX_OBJECT,
    B2Error,
    B2QuotaError,
    B2ReconciliationRequired,
    B2StorageAdapter,
    Object,
    PostgresLedger,
    encode_artwork,
)
from scripts.generate_local_mp3_manifest import generate_manifest, owned_tracks


def load_manifest(path):
    rows = json.loads(Path(path).read_text())
    if not isinstance(rows, list) or not rows:
        raise ValueError("Manifest must be a nonempty JSON array")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"owner", "track_id", "file"}:
            raise ValueError("Each entry requires owner, track_id and file")
        if not isinstance(row["owner"], str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,32}", row["owner"]
        ):
            raise ValueError("Invalid owner")
        if not isinstance(row["track_id"], str) or not re.fullmatch(
            r"[a-f0-9]{64}", row["track_id"]
        ):
            raise ValueError("Track ID must be the original SHA-256")
        if not isinstance(row["file"], str) or not row["file"]:
            raise ValueError("Invalid local filename")
        key = row["owner"], row["track_id"]
        if key in seen:
            raise ValueError("Duplicate account/track entry")
        seen.add(key)
    return rows


def local_bytes(root, row):
    root = Path(root).resolve(strict=True)
    path = (root / row["file"]).resolve(strict=True)
    if (
        not path.is_relative_to(root)
        or path.suffix.lower() != ".mp3"
        or not path.is_file()
    ):
        raise ValueError("Source must be an MP3 inside the source directory")
    with path.open("rb") as source:
        data = source.read(MAX_OBJECT + 1)
    if not 0 < len(data) <= MAX_OBJECT:
        raise ValueError("Source size exceeds the B2 object limit or is empty")
    if hashlib.sha256(data).hexdigest() != row["track_id"]:
        raise ValueError("Original MP3 hash does not match track ID")
    return data


def local_embedded_artwork(root, row):
    """Extract normalized embedded art from the same validated migration file."""
    root = Path(root).resolve(strict=True)
    path = (root / row["file"]).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Source must be a file inside the source directory")
    try:
        for tag in ID3(str(path)).values():
            if not isinstance(tag, APIC) or not tag.data:
                continue
            with Image.open(BytesIO(tag.data)) as image:
                if (
                    image.width < 1
                    or image.height < 1
                    or image.width * image.height > 20_000_000
                ):
                    return None
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((600, 600), Image.Resampling.LANCZOS)
                output = BytesIO()
                image.save(output, format="JPEG", quality=90, optimize=True)
                return output.getvalue()
    except (ID3NoHeaderError, OSError, ValueError, Image.DecompressionBombError):
        return None
    return None


def retained(connection, row):
    """Read a ready mapping through its tenant-scoped runtime API."""
    result = (
        connection.execute(
            sa.text("SELECT * FROM vervfy_b2.get_track_object(:track_id)"),
            row,
        )
        .mappings()
        .one_or_none()
    )
    return Object(**result) if result else None


def retained_artwork(connection, row):
    """Read the current ready cover through the tenant-scoped runtime API."""
    result = (
        connection.execute(
            sa.text("SELECT * FROM vervfy_b2.get_track_artwork(:track_id)"),
            row,
        )
        .mappings()
        .one_or_none()
    )
    return Object(**result) if result else None


def has_held_artwork(connection, row):
    """Check for any retained pending cover allocation using the scoped API."""
    return connection.execute(
        sa.text("SELECT vervfy_b2.has_held_track_artwork(:track_id)"), row
    ).scalar_one()


def embedded_artwork_is_recoverable(track, artwork):
    """Allow a verified embedded copy without dropping a Supabase reference."""
    if artwork is None or track["cover_source"] not in (
        None, "embedded", "unknown", "placeholder"
    ):
        return False
    # A managed or URL cover may be copied sidecar-only when the track already
    # identifies its artwork as embedded. User and unknown managed covers stay
    # authoritative, and are never fetched from Supabase Storage here.
    if (track["cover_path"] or track["cover_url"]) and track["cover_source"] != "embedded":
        return False
    if track["cover_data"] is not None:
        try:
            return encode_artwork(bytes(track["cover_data"])) == encode_artwork(artwork)
        except (B2Error, OSError, ValueError):
            return False
    return True


def verify_runtime_connection(engine):
    """Confirm the explicitly configured connection is tenant-scoped runtime."""
    if engine.dialect.name != "postgresql":
        raise ValueError("PostgreSQL ledger required")
    with engine.connect() as connection:
        role = connection.exec_driver_sql("SELECT current_user").scalar_one()
        connection.exec_driver_sql("SELECT 1").scalar_one()
    if role != "app_runtime":
        raise ValueError("Tenant-scoped app_runtime database role required")


def open_artwork_journal(path):
    """Lock a private local journal so uncertain cover uploads are never retried."""
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Artwork journal must be a regular file")
        with os.fdopen(os.dup(fd), "r+b") as journal_file:
            journal_file.seek(0)
            raw = journal_file.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Artwork journal is too large")
            state = json.loads(raw) if raw else {"version": 1, "attempted": []}
        if (
            not isinstance(state, dict)
            or state.get("version") != 1
            or not isinstance(state.get("attempted"), list)
            or any(not isinstance(key, str) for key in state["attempted"])
        ):
            raise ValueError("Artwork journal format is invalid")
        return fd, state
    except Exception:
        os.close(fd)
        raise


def record_artwork_attempt(fd, state, key):
    """Persist the attempt before provider I/O; fsync makes restart blocking durable."""
    state["attempted"] = sorted(set(state["attempted"]) | {key})
    payload = json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    view = memoryview(payload)
    while view:
        view = view[os.write(fd, view):]
    os.fsync(fd)


def sanitized_failure_reason(exc):
    """Stable diagnostic codes only; never expose driver or provider messages."""
    if isinstance(exc, B2QuotaError):
        return "storage_quota_rejected"
    if isinstance(exc, B2Error):
        # These exact messages are emitted by our own guarded code paths. Map
        # them to fixed codes; never copy exception text into a result.
        known = {
            "Track migration is busy": "track_migration_busy",
            "Existing allocation conflicts with source": (
                "existing_allocation_conflict"
            ),
            "B2 operation rejected by storage policy": (
                "storage_policy_or_actor_rejected"
            ),
            "Account context required": "storage_actor_context_missing",
            "B2 bucket must be private": "storage_bucket_policy_rejected",
            "B2 inventory needs reconciliation": "storage_inventory_reconciliation_required",
            "Unaccounted B2 inventory": "storage_inventory_policy_rejected",
            "B2 response version, status or size differs": (
                "storage_upload_verification_failed"
            ),
            "B2 checksum or length differs": "storage_upload_verification_failed",
            "B2 upload unconfirmed; allocation retained": (
                "storage_upload_unconfirmed_allocation_retained"
            ),
            "B2 upload completion unknown": (
                "storage_upload_unconfirmed_allocation_retained"
            ),
            "B2 requires the private PostgreSQL ledger": (
                "storage_ledger_configuration_invalid"
            ),
            "B2 upload was not started": "storage_preflight_rejected",
        }
        return known.get(str(exc), "storage_policy_rejected")
    if isinstance(exc, (ValueError, OSError)):
        return "input_or_track_validation_failed"
    if isinstance(exc, sa.exc.SQLAlchemyError):
        original = getattr(exc, "orig", None)
        state = (
            getattr(original, "sqlstate", None)
            or getattr(original, "pgcode", None)
            or getattr(getattr(original, "diag", None), "sqlstate", None)
        )
        if state == "54000":
            return "storage_quota_rejected"
        if state in {"42501", "55000", "22023", "23505"}:
            return "storage_policy_or_access_rejected"
        return "database_operation_failed"
    return "operation_failed"


class LocalApplyConfigurationError(ValueError):
    """Missing explicit local apply configuration, with safe variable names."""


def require_local_apply_config(env):
    """Fail early when explicit local apply credentials are absent or blank."""
    required = (
        "LOCAL_MP3_MIGRATION_DATABASE_URL",
        "LOCAL_MP3_MIGRATION_B2_KEY_ID",
        "LOCAL_MP3_MIGRATION_B2_APPLICATION_KEY",
    )
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        # Variable names are safe to report; values are never included.
        raise LocalApplyConfigurationError(
            "Required local apply configuration missing: " + ", ".join(missing)
        )


def run_batch(
    engine, adapter, rows, root, *, dry_run=True, artwork_journal=None,
    persist_artwork_attempt=None,
):
    """DB is the checkpoint. No checkpoint file can authorize a second PUT.

    Private B2 state is accessed only through existing tenant-scoped functions.
    Apply quota admission remains in the existing reservation functions/triggers.
    Dry-run cannot preview private quota totals or held mappings with the current
    APIs, so its estimate is advisory and apply remains authoritative.
    """
    if engine.dialect.name != "postgresql":
        raise ValueError("PostgreSQL ledger required")
    if not dry_run and adapter is None:
        raise ValueError("Explicit B2 adapter required")
    results = []
    for row in rows:
        result = {"owner": row["owner"], "track_id": row["track_id"]}
        try:
            data = local_bytes(root, row)
            result["source_size_bytes"] = len(data)
            art = local_embedded_artwork(root, row)
            result["embedded_cover_available"] = art is not None
            with engine.begin() as c:
                if dry_run:
                    c.exec_driver_sql("SET TRANSACTION READ ONLY")
                else:
                    # Held across I/O. A lost connection cannot permit a second
                    # PUT: any successor sees the committed retained allocation.
                    locked = c.execute(
                        sa.text(
                            "SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))"
                        ),
                        {"key": "local-b2:" + row["owner"] + ":" + row["track_id"]},
                    ).scalar_one()
                    if not locked:
                        raise B2Error("Track migration is busy")
                PostgresLedger._set_actor(c, row["owner"])
                track = (
                    c.execute(
                        sa.text(
                            """
                    SELECT storage_path,size_bytes,cover_source,has_cover,
                           cover_data,cover_path,cover_url,media_version FROM public.tracks
                    WHERE user_id=:owner AND id=:track_id
                """
                            + (" FOR SHARE" if not dry_run else "")
                        ),
                        row,
                    )
                    .mappings()
                    .one_or_none()
                )
                if not track or not track["storage_path"]:
                    raise ValueError("Owned Supabase track not found")
                if track["size_bytes"] not in (0, len(data)):
                    raise ValueError("Original MP3 size differs from track")
                result["held_artwork_allocation"] = has_held_artwork(c, row)
                existing_art = retained_artwork(c, row)
                if result["held_artwork_allocation"]:
                    result["status"] = "needs_reconciliation"
                    result["reason"] = "held_artwork_allocation_found"
                    result["artwork_status"] = "needs_reconciliation"
                    result["artwork_reason"] = "held_artwork_allocation_found"
                    results.append(result)
                    continue
                obj = retained(c, row)
                if obj and (
                    obj.digest != row["track_id"]
                    or obj.size != len(data)
                    or obj.content_type != "audio/mpeg"
                ):
                    raise B2Error("Existing allocation conflicts with source")
                if obj and obj.state == "ready":
                    result["status"] = "already_ready"
                elif dry_run:
                    result["status"] = "would_migrate"
                elif obj:
                    raise B2ReconciliationRequired(
                        "Retained track allocation requires reconciliation"
                    )
                else:
                    # Unique(owner,track) and quota admission commit together.
                    # Concurrent callers outside this runner also cannot allocate twice.
                    adapter.prepare_upload(row["owner"])
                    obj = adapter.ledger.reserve_track(
                        row["owner"], row["track_id"], data
                    )
                    version = adapter._upload_verified(obj, data)
                    adapter.ledger.ready(obj, version)
                    result["status"] = "migrated"
            if result.get("status") in {"migrated", "already_ready", "would_migrate"}:
                # Both mappings and held state were inspected before any audio
                # upload, so a hidden cover hold cannot leave an audio-only
                # partial recovery.
                result["b2_artwork_status"] = "ready" if existing_art else "missing"
                if existing_art:
                    result["artwork_status"] = "already_ready"
                    if art:
                        encoded_art = encode_artwork(art)
                        result["embedded_cover_matches_b2"] = (
                            existing_art.state == "ready"
                            and existing_art.digest == hashlib.sha256(encoded_art).hexdigest()
                            and existing_art.size == len(encoded_art)
                            and existing_art.content_type == "image/webp"
                        )
                elif track["cover_source"] == "user":
                    result["artwork_status"] = "user_artwork_preserved"
                elif track["cover_source"] not in (
                    None, "embedded", "unknown", "placeholder"
                ):
                    result["artwork_status"] = "existing_artwork_preserved"
                elif art is None:
                    result["artwork_status"] = "no_embedded_artwork"
                elif not embedded_artwork_is_recoverable(track, art):
                    result["artwork_status"] = "existing_artwork_preserved"
                else:
                    encoded_art = encode_artwork(art)
                    if dry_run:
                        result["artwork_status"] = "would_restore"
                        result["artwork_size_bytes"] = len(encoded_art)
                    elif (
                        artwork_journal is not None
                        and f"{row['owner']}:{row['track_id']}" in artwork_journal
                    ):
                        result["artwork_status"] = "needs_reconciliation"
                        result["artwork_reason"] = "previous_artwork_attempt_recorded"
                    else:
                        try:
                            if persist_artwork_attempt is None:
                                raise B2Error("Artwork attempt journal required")
                            persist_artwork_attempt(f"{row['owner']}:{row['track_id']}")
                            adapter.copy_artwork_for_track(
                                row["owner"], row["track_id"], encoded_art,
                                expected_version=track["media_version"],
                            )
                            result["artwork_status"] = "restored"
                            result["artwork_size_bytes"] = len(encoded_art)
                        except Exception as exc:  # sanitize provider/DB diagnostics
                            result["artwork_status"] = "blocked"
                            result["artwork_reason"] = sanitized_failure_reason(exc)
        except B2QuotaError as exc:
            result["status"] = "quota_blocked"
            result["reason"] = sanitized_failure_reason(exc)
        except B2ReconciliationRequired:
            result["status"] = "needs_reconciliation"
            result["reason"] = "retained_allocation_not_visible_through_runtime_api"
        except Exception as exc:  # noqa: BLE001 - SDK exceptions may contain secrets
            result["status"] = "blocked"
            result["reason"] = sanitized_failure_reason(exc)
            result["exception_type"] = type(exc).__name__
        results.append(result)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest", help="reviewed account/track/file JSON array")
    source.add_argument("--owner", help="discover exact-hash matches for one account")
    parser.add_argument("--source-root", required=True)
    parser.add_argument(
        "--journal-file",
        help="private local recovery journal; required with --apply",
    )
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=100)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="default; database reads only, no B2 client",
    )
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    engine = client = journal_fd = None
    journal = None
    try:
        if args.offset < 0 or not 1 <= args.batch_size <= 1000:
            raise ValueError("Invalid batch bounds")
        if args.apply:
            require_local_apply_config(os.environ)
            if not args.journal_file:
                raise ValueError("--journal-file is required with --apply")
            journal_fd, journal = open_artwork_journal(args.journal_file)
        url = os.environ["LOCAL_MP3_MIGRATION_DATABASE_URL"]
        engine = sa.create_engine(url, isolation_level="READ COMMITTED")
        verify_runtime_connection(engine)
        matching_report = None
        if args.owner:
            matching_report = generate_manifest(
                args.source_root, args.owner, owned_tracks(engine, args.owner)
            )
            source_rows = matching_report["recovery_manifest"]
        else:
            source_rows = load_manifest(args.manifest)
        rows = source_rows[args.offset : args.offset + args.batch_size]
        adapter = None
        if args.apply:
            from b2_s3 import build_s3_transport

            client = build_s3_transport(
                os.environ["LOCAL_MP3_MIGRATION_B2_KEY_ID"].strip(),
                os.environ["LOCAL_MP3_MIGRATION_B2_APPLICATION_KEY"].strip(),
            )
            adapter = B2StorageAdapter(PostgresLedger(engine), client, None)
        results = run_batch(
            engine, adapter, rows, args.source_root, dry_run=not args.apply,
            artwork_journal=set(journal["attempted"]) if journal else None,
            persist_artwork_attempt=(
                lambda key: record_artwork_attempt(journal_fd, journal, key)
                if journal_fd is not None else None
            ),
        )
        audio_bytes = sum(
            r.get("source_size_bytes", 0)
            for r in results
            if r.get("status") == "would_migrate"
        )
        artwork_bytes = sum(
            r.get("artwork_size_bytes", 0)
            for r in results
            if r.get("artwork_status") == "would_restore"
        )
        summary = {
            "tracks_processed": len(results),
            "audio_missing_from_b2": sum(
                r.get("status") == "would_migrate" for r in results
            ),
            "healthy_audio_skipped": sum(
                r.get("status") == "already_ready" for r in results
            ),
            "covers_recoverable": sum(
                r.get("artwork_status") == "would_restore" for r in results
            ),
            "b2_cover_mappings_missing": sum(
                r.get("b2_artwork_status") == "missing" for r in results
            ),
            "embedded_covers_found": sum(
                r.get("embedded_cover_available") is True for r in results
            ),
            "ambiguous_or_blocked": sum(
                r.get("status") in {"blocked", "needs_reconciliation"}
                or r.get("artwork_status") in {"blocked", "needs_reconciliation"}
                for r in results
            ),
            "tracks_with_held_artwork_allocations": sum(
                r.get("held_artwork_allocation") is True for r in results
            ),
            "projected_additional_b2_storage_bytes": audio_bytes + artwork_bytes,
            "projected_verification_egress_bytes": audio_bytes + artwork_bytes,
            "exact_remaining_quota_available": False,
        }
        output = {"summary": summary, "results": results}
        if matching_report is not None:
            output["local_matching"] = {
                "matched_tracks": len(matching_report["recovery_manifest"]),
                "missing_audio_candidates": len(matching_report["manifest"]),
                "already_migrated": len(matching_report["already_migrated"]),
                "unmatched_files": len(matching_report["unmatched"]),
                "duplicate_local_matches": len(matching_report["duplicates"]),
                "needs_reconciliation": len(matching_report["needs_reconciliation"]),
                "invalid_sources": len(matching_report["invalid"]),
                "source_bytes": matching_report["recovery_manifest_bytes"],
            }
        print(json.dumps(output, indent=2))
        return int(
            any(
                r["status"] in {"blocked", "quota_blocked", "needs_reconciliation"}
                or r.get("artwork_status") in {
                    "blocked", "quota_blocked", "needs_reconciliation"
                }
                for r in results
            )
        )
    except LocalApplyConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (KeyError, ValueError, OSError, B2Error, sa.exc.SQLAlchemyError):
        print(
            "Migration configuration or input invalid; details suppressed",
            file=sys.stderr,
        )
        return 2
    finally:
        if client is not None:
            client.close()
        if engine is not None:
            engine.dispose()
        if journal_fd is not None:
            os.close(journal_fd)


if __name__ == "__main__":
    raise SystemExit(main())
