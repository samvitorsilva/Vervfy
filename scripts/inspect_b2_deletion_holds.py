"""Read-only inspection of held B2 account-deletion outbox items.

This script never calls a B2 mutation API and never writes to PostgreSQL.
It requires the worker to remain disabled. The database deletion gate is read and reported, never changed.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import argparse
import base64
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from b2_storage import BUCKET, ENDPOINT, REGION
from scripts.production_migration import load_target

BUCKET_ID = "742cde134e212d41a22a0f1a"
VERSION_RE = re.compile(r"[^\x00-\x20\x7f]{1,1024}\Z")


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required setting {name} is missing")
    return value


def _authorized_deletion_key():
    key_id = _required("VERVFY_B2_DELETION_KEY_ID")
    app_key = _required("VERVFY_B2_DELETION_APPLICATION_KEY")
    if (
        key_id == os.environ.get("VERVFY_B2_KEY_ID")
        or app_key == os.environ.get("VERVFY_B2_APPLICATION_KEY")
    ):
        raise RuntimeError("Deletion credentials must be separate from upload credentials")

    basic = base64.b64encode(f"{key_id}:{app_key}".encode()).decode("ascii")
    request = urllib.request.Request(
        "https://api.backblazeb2.com/b2api/v4/b2_authorize_account",
        headers={"Authorization": f"Basic {basic}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"B2 authorization returned HTTP {exc.code}") from None
    except Exception:
        raise RuntimeError("B2 authorization failed; provider details suppressed") from None

    allowed = payload.get("apiInfo", {}).get("storageApi", {}).get("allowed", {})
    if (
        allowed.get("buckets") != [{"id": BUCKET_ID, "name": BUCKET}]
        or allowed.get("namePrefix") != "media/"
        or set(allowed.get("capabilities", [])) != {"listFiles", "deleteFiles"}
    ):
        raise RuntimeError("B2 deletion key scope differs from the reviewed scope")

    import boto3
    from botocore.config import Config

    return boto3.session.Session(
        aws_access_key_id=key_id,
        aws_secret_access_key=app_key,
        region_name=REGION,
    ).client(
        "s3",
        endpoint_url=ENDPOINT,
        config=Config(
            signature_version="s3v4",
            connect_timeout=3,
            read_timeout=5,
            retries={"total_max_attempts": 1, "mode": "standard"},
            s3={"addressing_style": "path"},
            proxies={},
        ),
    )


def _list_exact_key(client, object_key: str):
    """List all versions for exactly one canonical media key; no writes."""
    versions = []
    markers = []
    key_marker = None
    version_marker = None
    seen_markers = set()

    for _ in range(20):
        params = {"Bucket": BUCKET, "Prefix": object_key, "MaxKeys": 1000}
        if key_marker is not None:
            params["KeyMarker"] = key_marker
            params["VersionIdMarker"] = version_marker
        response = client.list_object_versions(**params)
        metadata = response.get("ResponseMetadata", {})
        if metadata.get("HTTPStatusCode") != 200 or type(response.get("IsTruncated")) is not bool:
            return "unconfirmed", None

        page_versions = response.get("Versions", [])
        page_markers = response.get("DeleteMarkers", [])
        if not isinstance(page_versions, list) or not isinstance(page_markers, list):
            return "invalid_response", None
        for item in page_versions:
            if not isinstance(item, dict) or item.get("Key") != object_key:
                return "unexpected_key", None
            version_id = item.get("VersionId")
            size = item.get("Size")
            if (
                not isinstance(version_id, str)
                or VERSION_RE.fullmatch(version_id) is None
                or version_id == "null"
                or type(size) is not int
                or size <= 0
            ):
                return "malformed_version", None
            versions.append((version_id, size))
        for item in page_markers:
            if not isinstance(item, dict) or item.get("Key") != object_key:
                return "unexpected_delete_marker_key", None
            markers.append(item)

        if response["IsTruncated"] is False:
            if markers:
                return "delete_marker_present", {"versions": len(versions), "delete_markers": len(markers)}
            return "listed", versions

        next_key = response.get("NextKeyMarker")
        next_version = response.get("NextVersionIdMarker")
        marker_pair = (next_key, next_version)
        if (
            next_key != object_key
            or not isinstance(next_version, str)
            or VERSION_RE.fullmatch(next_version) is None
            or marker_pair in seen_markers
        ):
            return "pagination_anomaly", None
        seen_markers.add(marker_pair)
        key_marker, version_marker = marker_pair

    return "pagination_limit", None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only inspection of all held B2 account-deletion items."
    )
    parser.parse_args(argv)

    if os.environ.get("VERVFY_B2_DELETION_WORKER_ENABLED", "0").strip() != "0":
        raise RuntimeError("Stop: B2 deletion worker must remain disabled")
    target = load_target()
    engine = create_engine(
        target.url,
        poolclass=NullPool,
        connect_args={"application_name": "vervfy-b2-read-only-hold-inspection", "connect_timeout": 5},
    )
    client = None
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text("SET TRANSACTION READ ONLY"))
                identity = connection.execute(text("SELECT session_user,current_user,current_database()")).one()
                if tuple(identity) != ("vervfy_prod_migrator", "vervfy_prod_migrator", "postgres"):
                    raise RuntimeError("Production database identity is not verified")
                connection.execute(text("SET LOCAL ROLE vervfy_b2_deletion_owner"))
                gate = connection.execute(text(
                    "SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton"
                )).scalar_one()
                if type(gate) is not bool:
                    raise RuntimeError("Stop: database deletion gate state is not a boolean")
                rows = connection.execute(text("""
                    SELECT r.owner, i.object_id, i.object_key, i.provider_version_id,
                           i.size, i.status, i.source_state, i.failure_code
                    FROM vervfy_b2.account_deletion_items i
                    JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
                    WHERE i.status='held'
                    ORDER BY r.owner, i.object_id
                """)).mappings().all()
                transaction.commit()
            except BaseException:
                transaction.rollback()
                raise

        client = _authorized_deletion_key()
        counts = {}
        for row in rows:
            object_id = UUID(str(row["object_id"]))
            expected_key = f"media/{object_id}"
            if row["object_key"] != expected_key:
                raise RuntimeError("Stop: ledger object key does not match its UUID")
            if row["provider_version_id"] is None:
                result = "no_pinned_version_source_held"
            else:
                result, versions = _list_exact_key(client, expected_key)
                if result == "listed":
                    if len(versions) == 0:
                        result = "provider_absent"
                    elif len(versions) == 1 and versions[0] == (
                        row["provider_version_id"], row["size"]
                    ):
                        result = "single_exact_version_matches"
                    elif len(versions) == 1:
                        result = "single_version_mismatch"
                    else:
                        result = "multiple_versions"
            counts[result] = counts.get(result, 0) + 1

        print("Read-only B2 held-item inspection")
        print("Database deletion gate: " + ("enabled" if gate else "closed") + " (read-only; unchanged)")
        print("Deletion worker: disabled (required local setting)")
        print(f"All held ledger rows inspected: {len(rows)}")
        print("Held items by source state and failure code:")
        held_groups = {}
        for row in rows:
            group = (row["source_state"], row["failure_code"] or "(none)")
            held_groups[group] = held_groups.get(group, 0) + 1
        for (source_state, failure_code), count in sorted(held_groups.items()):
            print(f"source_state={source_state}, failure_code={failure_code}: {count}")
        print("B2 exact-key inspection results:")
        for reason, count in sorted(counts.items()):
            print(f"{reason}: {count}")
        print("No B2 objects or database rows were changed.")
    finally:
        engine.dispose()
        if client is not None:
            close = getattr(client, "close", None)
            if callable(close):
                close()


if __name__ == "__main__":
    main()
