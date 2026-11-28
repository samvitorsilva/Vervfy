"""Standalone B2 experiment. Intentionally unreachable from application dispatch.

A disposable SQLite ledger accounts for every attempted PUT, including failures.
It must never be used as a replacement for the application's PostgreSQL ledger.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

CACHE_CONTROL = "private, no-store, max-age=0, must-revalidate"
MAX_OBJECT_BYTES = 2 * 1024 * 1024


class RehearsalError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    region: str
    bucket: str
    namespace: uuid.UUID
    budget_bytes: int = 8 * 1024 * 1024
    tenant_bytes: int = 4 * 1024 * 1024
    key_id: str = field(default="", repr=False)
    secret: str = field(default="", repr=False)

    def __post_init__(self):
        if (
            not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]{3}", self.region)
            or not re.fullmatch(r"vervfy-b2-test-[a-z0-9][a-z0-9-]{0,40}", self.bucket)
            or not isinstance(self.namespace, uuid.UUID)
            or self.namespace.int == 0
            or type(self.budget_bytes) is not int
            or type(self.tenant_bytes) is not int
            or not 1 <= self.tenant_bytes <= self.budget_bytes <= 32 * 1024 * 1024
        ):
            raise RehearsalError("Invalid disposable B2 configuration")

    @property
    def endpoint(self):
        return f"https://s3.{self.region}.backblazeb2.com"


def live_client(settings: Settings, confirmation: str):
    """Explicit keys only: never discover AWS credentials or instance metadata."""
    if (
        os.environ.get("VERVFY_ENVIRONMENT") != "b2-rehearsal"
        or os.environ.get("ENVIRONMENT", "b2-rehearsal") != "b2-rehearsal"
        or confirmation != settings.bucket
        or not settings.key_id
        or not settings.secret
        or any(
            os.environ.get(k)
            for k in (
                "DATABASE_URL",
                "MIGRATION_DATABASE_URL",
                "SUPABASE_URL",
                "SUPABASE_SERVICE_KEY",
                "SUPABASE_BUCKET",
            )
        )
    ):
        raise RehearsalError("Live rehearsal requires explicit isolated configuration")
    session = boto3.session.Session(
        aws_access_key_id=settings.key_id,
        aws_secret_access_key=settings.secret,
        region_name=settings.region,
    )
    client = session.client(
        "s3",
        endpoint_url=settings.endpoint,
        config=Config(
            signature_version="s3v4",
            connect_timeout=5,
            read_timeout=5,
            retries={"total_max_attempts": 1, "mode": "standard"},
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            proxies={},
        ),
    )
    # Reject endpoint redirects and *all* SDK retries, including S3 region redirects.
    attempts = set()

    def begin_call(model, **kwargs):
        if model.name not in {
            "GetBucketAcl",
            "ListObjectVersions",
            "PutObject",
            "GetObject",
        }:
            raise RehearsalError("Unsupported rehearsal operation")
        attempts.clear()

    def check_send(request, **kwargs):
        parts = urlsplit(request.url)
        if f"{parts.scheme}://{parts.netloc}" != settings.endpoint or not (
            parts.path == f"/{settings.bucket}"
            or parts.path.startswith(f"/{settings.bucket}/")
        ):
            raise RehearsalError("B2 request escaped the disposable bucket")
        fingerprint = (request.method, request.url)
        if fingerprint in attempts:
            raise RehearsalError("Automatic B2 retries are disabled")
        attempts.add(fingerprint)

    client.meta.events.register("before-call.s3", begin_call)
    client.meta.events.register("before-send.s3", check_send)
    return client


class Ledger:
    """One immutable destination and budget; BEGIN IMMEDIATE serializes admissions."""

    def __init__(self, path: Path, settings: Settings):
        if path.is_symlink():
            raise RehearsalError("Ledger cannot be a symbolic link")
        self.path = path
        self.settings = settings
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY CHECK(id=1), endpoint TEXT, bucket TEXT, namespace TEXT, budget INTEGER, tenant INTEGER)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS objects (key TEXT PRIMARY KEY, owner TEXT NOT NULL, size INTEGER NOT NULL CHECK(size>0), digest TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('held','ready')), version TEXT)"
            )
            expected = (
                settings.endpoint,
                settings.bucket,
                str(settings.namespace),
                settings.budget_bytes,
                settings.tenant_bytes,
            )
            db.execute("INSERT OR IGNORE INTO config VALUES (1,?,?,?,?,?)", expected)
            if (
                db.execute(
                    "SELECT endpoint,bucket,namespace,budget,tenant FROM config WHERE id=1"
                ).fetchone()
                != expected
            ):
                raise RehearsalError(
                    "Ledger destination or ceilings differ; do not reset it"
                )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def reserve(self, owner, data):
        if not isinstance(owner, str) or not re.fullmatch(
            r"synthetic-[a-z0-9-]{1,20}", owner
        ):
            raise RehearsalError("Only synthetic rehearsal identities are accepted")
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_OBJECT_BYTES:
            raise RehearsalError("Synthetic object must contain 1 byte to 2 MiB")
        digest = hashlib.sha256(data).hexdigest()
        key = f"v2/{self.settings.namespace}/{owner}/audio/{uuid.uuid4()}.wav"
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            total, tenant = db.execute(
                "SELECT COALESCE(SUM(size),0), COALESCE(SUM(CASE WHEN owner=? THEN size ELSE 0 END),0) FROM objects",
                (owner,),
            ).fetchone()
            if (
                total + len(data) > self.settings.budget_bytes
                or tenant + len(data) > self.settings.tenant_bytes
            ):
                raise RehearsalError("Retained rehearsal byte ceiling reached")
            db.execute(
                "INSERT INTO objects VALUES (?,?,?,?,'held',NULL)",
                (key, owner, len(data), digest),
            )
        return key

    def ready(self, key, version):
        with self.connect() as db:
            updated = db.execute(
                "UPDATE objects SET state='ready',version=? WHERE key=? AND state='held'",
                (version, key),
            )
            if updated.rowcount != 1:
                raise RehearsalError("Rehearsal allocation is not held")

    def owned(self, owner, key):
        with self.connect() as db:
            row = db.execute(
                "SELECT size,digest,version FROM objects WHERE owner=? AND key=? AND state='ready'",
                (owner, key),
            ).fetchone()
        if not row:
            raise RehearsalError(
                "Verified object unavailable for this synthetic account"
            )
        return row


class B2Rehearsal:
    """No delete, retry-upload, provider registration, or application DB operations."""

    def __init__(self, settings: Settings, ledger: Ledger, client):
        if ledger.settings != settings:
            raise RehearsalError("Rehearsal settings differ from ledger")
        self.settings, self.ledger, self.client = settings, ledger, client

    def _get(self, key, version, size, digest, byte_range=None):
        params = {"Bucket": self.settings.bucket, "Key": key, "VersionId": version}
        if byte_range is not None:
            start, end = byte_range
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start <= end < size
            ):
                raise RehearsalError("Invalid bounded byte range")
            params["Range"] = f"bytes={start}-{end}"
        response = self.client.get_object(**params)
        body = response["Body"]
        try:
            expected_size = size if byte_range is None else end - start + 1
            expected_status = 200 if byte_range is None else 206
            if (
                response.get("VersionId") != version
                or response.get("ContentLength") != expected_size
                or response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                != expected_status
            ):
                raise RehearsalError("B2 version or length verification failed")
            if (
                byte_range is not None
                and response.get("ContentRange") != f"bytes {start}-{end}/{size}"
            ):
                raise RehearsalError("B2 did not honor the requested byte range")
            result = bytearray()
            deadline = time.monotonic() + 30
            while True:
                if time.monotonic() > deadline:
                    raise RehearsalError("B2 read exceeded its verification deadline")
                chunk = body.read(min(65536, expected_size + 1 - len(result)))
                if not chunk:
                    break
                result.extend(chunk)
                if len(result) > expected_size:
                    raise RehearsalError("B2 response exceeded its reserved size")
            if len(result) != expected_size or (
                byte_range is None and hashlib.sha256(result).hexdigest() != digest
            ):
                raise RehearsalError("B2 content verification failed")
            return bytes(result)
        finally:
            body.close()

    def _inventory(self):
        # A dedicated bucket must have no unaccounted historical versions.
        response = self.client.list_object_versions(
            Bucket=self.settings.bucket, MaxKeys=1000
        )
        if response.get("IsTruncated") or response.get("DeleteMarkers"):
            raise RehearsalError("B2 inventory requires manual review")
        with self.ledger.connect() as db:
            recorded = {
                key: (size, version)
                for key, size, version in db.execute(
                    "SELECT key,size,version FROM objects"
                )
            }
        seen = set()
        for obj in response.get("Versions", []):
            key, version = obj.get("Key"), obj.get("VersionId")
            record = recorded.get(key)
            if (
                record is None
                or key in seen
                or obj.get("Size") != record[0]
                or not version
                or version == "null"
                or (record[1] is not None and version != record[1])
            ):
                raise RehearsalError("Unaccounted B2 inventory; uploads blocked")
            seen.add(key)

    def upload(self, owner: str, data: bytes):
        # Charge BEFORE sending; every new attempt gets a fresh key and full charge.
        key = self.ledger.reserve(owner, data)
        try:
            acl = self.client.get_bucket_acl(Bucket=self.settings.bucket)
            grants = acl.get("Grants", [])
            owner_id = acl.get("Owner", {}).get("ID")
            if (
                not owner_id
                or not grants
                or any(
                    grant.get("Grantee", {}).get("Type") != "CanonicalUser"
                    or grant.get("Grantee", {}).get("ID") != owner_id
                    for grant in grants
                )
            ):
                raise RehearsalError("Disposable B2 bucket must be private")
            self._inventory()
            response = self.client.put_object(
                Bucket=self.settings.bucket,
                Key=key,
                Body=data,
                ContentLength=len(data),
                ContentType="audio/wav",
                CacheControl=CACHE_CONTROL,
                Metadata={"sha256": hashlib.sha256(data).hexdigest()},
            )
            version = response.get("VersionId")
            if (
                not isinstance(version, str)
                or not version
                or version == "null"
                or len(version) > 1024
                or response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            ):
                raise RehearsalError(
                    "B2 upload version is unconfirmed; allocation retained"
                )
            self._get(key, version, len(data), hashlib.sha256(data).hexdigest())
            self.ledger.ready(key, version)
            return key
        except (BotoCoreError, ClientError, OSError, ValueError, KeyError):
            raise RehearsalError("B2 upload unconfirmed; allocation retained") from None

    def download(self, owner, key, byte_range=None):
        size, digest, version = self.ledger.owned(owner, key)
        try:
            return self._get(key, version, size, digest, byte_range)
        except (BotoCoreError, ClientError, OSError, ValueError, KeyError):
            raise RehearsalError("B2 download verification failed") from None

    def playback_url(self, owner, key, ttl=60):
        _, _, version = self.ledger.owned(owner, key)
        if type(ttl) is not int or not 1 <= ttl <= 300:
            raise RehearsalError("Playback lease must last 1 to 300 seconds")
        try:
            return self.client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self.settings.bucket,
                    "Key": key,
                    "VersionId": version,
                    "ResponseCacheControl": CACHE_CONTROL,
                },
                ExpiresIn=ttl,
                HttpMethod="GET",
            )
        except (BotoCoreError, ClientError, ValueError):
            raise RehearsalError("B2 playback signing failed") from None
