"""Dormant B2 S3 adapter. Not registered or mounted by the application.

Only explicit injected clients/ledgers are accepted. No credential discovery,
network connection, bootstrap or provider switch occurs on import.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlencode

import sqlalchemy as sa

BUCKET = "vervfy-aiudio"
REGION = "us-east-005"
ENDPOINT = "https://s3.us-east-005.backblazeb2.com"
PREFIX = "validation/"
STORAGE_CEILING = 9_000_000_000  # decimal GB, including all retained attempts
MAX_OBJECT = 64 * 1024 * 1024
AUDIO_TYPES = {
    "audio/mpeg",
    "audio/mp4",
    "audio/flac",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/aac",
}
CACHE_CONTROL = "private, no-store, max-age=0, must-revalidate"


class B2Error(RuntimeError):
    pass


class B2RangeError(B2Error):
    def __init__(self, size):
        super().__init__("Invalid or unsatisfiable byte range")
        self.size = size


@dataclass(frozen=True)
class Object:
    id: uuid.UUID
    owner: str
    size: int
    digest: str
    state: str
    version: str | None
    content_type: str = "audio/mpeg"

    @property
    def key(self):
        return f"{PREFIX}{self.id}"


class PostgresLedger:
    """Private PostgreSQL ledger; every admission commits before network I/O.

    The singleton row serializes storage and bandwidth admission across processes.
    Failed operations are never refunded. No schema creation or runtime grants.
    """

    def __init__(self, engine):
        if engine.dialect.name != "postgresql":
            raise B2Error("B2 requires the private PostgreSQL ledger")
        self.engine = engine

    def _policy(self, c):
        if c.get_isolation_level() != "READ COMMITTED":
            raise B2Error("B2 admission requires READ COMMITTED")
        row = (
            c.execute(sa.text("SELECT * FROM vervfy_b2.policy WHERE id=1 FOR UPDATE"))
            .mappings()
            .one()
        )
        if (row["bucket"], row["region"], row["endpoint"]) != (
            BUCKET,
            REGION,
            ENDPOINT,
        ):
            raise B2Error("B2 destination mismatch")
        return row

    def reserve(self, owner, data, content_type="audio/mpeg"):
        if not isinstance(owner, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,32}", owner
        ):
            raise B2Error("Account context required")
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_OBJECT:
            raise B2Error("B2 object size is invalid")
        if content_type not in AUDIO_TYPES:
            raise B2Error("Unsupported audio content type")
        obj = Object(
            uuid.uuid4(),
            owner,
            len(data),
            hashlib.sha256(data).hexdigest(),
            "held",
            None,
            content_type,
        )
        with self.engine.begin() as c:
            p = self._policy(c)
            if not c.execute(
                sa.text("SELECT 1 FROM public.users WHERE id=:owner"), {"owner": owner}
            ).scalar():
                raise B2Error("Account context required")
            total, tenant = c.execute(
                sa.text("""SELECT coalesce(sum(size),0),
                coalesce(sum(size) FILTER(WHERE owner=:owner),0) FROM vervfy_b2.objects"""),
                {"owner": owner},
            ).one()
            if (
                total + obj.size > min(p["storage_limit"], STORAGE_CEILING)
                or tenant + obj.size > p["tenant_limit"]
            ):
                raise B2Error("Retained B2 storage ceiling reached")
            c.execute(
                sa.text(
                    "INSERT INTO vervfy_b2.objects VALUES (:id,:owner,:size,:digest,'held',NULL,:content_type)"
                ),
                {
                    "id": obj.id,
                    "owner": owner,
                    "size": obj.size,
                    "digest": obj.digest,
                    "content_type": content_type,
                },
            )
        return obj

    def ready(self, obj, version):
        with self.engine.begin() as c:
            result = c.execute(
                sa.text("""UPDATE vervfy_b2.objects SET state='ready',version=:version
                WHERE id=:id AND owner=:owner AND state='held'"""),
                {"id": obj.id, "owner": obj.owner, "version": version},
            )
            if result.rowcount != 1:
                raise B2Error("B2 allocation is not held")

    def owned(self, owner, object_id):
        try:
            object_id = uuid.UUID(str(object_id))
        except (ValueError, TypeError, AttributeError):
            raise B2Error("Object unavailable") from None
        with self.engine.connect() as c:
            row = (
                c.execute(
                    sa.text(
                        "SELECT * FROM vervfy_b2.objects WHERE id=:id AND owner=:owner AND state='ready'"
                    ),
                    {"id": object_id, "owner": owner},
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            raise B2Error("Object unavailable")
        return Object(**row)

    def inventory(self):
        with self.engine.connect() as c:
            rows = c.execute(sa.text("SELECT * FROM vervfy_b2.objects")).mappings()
            return {obj.key: obj for obj in (Object(**row) for row in rows)}

    def charge(self, owner, count):
        if type(count) is not int or not 0 < count <= MAX_OBJECT:
            raise B2Error("Invalid bandwidth reservation")
        with self.engine.begin() as c:
            p = self._policy(c)
            # DB clock, UTC boundaries, fresh snapshot after the policy lock.
            daily, monthly, tenant_daily, tenant_monthly = c.execute(
                sa.text("""WITH bounds AS (
                SELECT date_trunc('day',clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS day,
                       date_trunc('month',clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS month)
                SELECT coalesce(sum(bytes) FILTER(WHERE charged_at>=day),0), coalesce(sum(bytes),0),
                       coalesce(sum(bytes) FILTER(WHERE charged_at>=day AND owner=:owner),0),
                       coalesce(sum(bytes) FILTER(WHERE owner=:owner),0)
                FROM vervfy_b2.egress CROSS JOIN bounds WHERE charged_at>=month"""),
                {"owner": owner},
            ).one()
            if any(
                used + count > p[limit]
                for used, limit in (
                    (daily, "daily_limit"),
                    (monthly, "monthly_limit"),
                    (tenant_daily, "tenant_daily_limit"),
                    (tenant_monthly, "tenant_monthly_limit"),
                )
            ):
                raise B2Error("B2 bandwidth ceiling reached")
            c.execute(
                sa.text(
                    "INSERT INTO vervfy_b2.egress(id,owner,bytes) VALUES (:id,:owner,:bytes)"
                ),
                {"id": uuid.uuid4(), "owner": owner, "bytes": count},
            )


@dataclass(frozen=True)
class PlaybackSigner:
    secret: bytes = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.secret, bytes) or len(self.secret) < 32:
            raise B2Error("Dedicated playback signing key required")

    def _mac(self, owner, obj, expires, purpose):
        message = f"b2-v1\n{owner}\n{obj.id}\n{obj.version}\n{expires}\n{purpose}"
        return hmac.new(self.secret, message.encode(), hashlib.sha256).hexdigest()

    def issue(self, owner, obj, purpose="playback", ttl=60):
        if (
            purpose not in ("playback", "offline")
            or type(ttl) is not int
            or not 1 <= ttl <= 60
        ):
            raise B2Error("Invalid playback lease")
        expires = int(time.time()) + ttl
        query = urlencode(
            {
                "expires": expires,
                "purpose": purpose,
                "signature": self._mac(owner, obj, expires, purpose),
            }
        )
        return f"/api/b2/objects/{obj.id}/content?{query}"

    def verify(self, owner, obj, expires, purpose, signature):
        now = int(time.time())
        if (
            type(expires) is not int
            or not now < expires <= now + 60
            or purpose not in ("playback", "offline")
        ):
            raise B2Error("Playback lease expired or invalid")
        if (
            not isinstance(signature, str)
            or not re.fullmatch(r"[0-9a-f]{64}", signature)
            or not hmac.compare_digest(
                signature, self._mac(owner, obj, expires, purpose)
            )
        ):
            raise B2Error("Playback lease invalid")


def parse_range(value, size):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 80:
        raise B2RangeError(size)
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match or not any(match.groups()):
        raise B2RangeError(size)
    first, last = match.groups()
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    else:
        suffix = int(last)
        if suffix <= 0:
            raise B2RangeError(size)
        start, end = max(0, size - suffix), size - 1
    if not 0 <= start <= end < size:
        raise B2RangeError(size)
    return start, end


class B2StorageAdapter:
    """Version-pinned single-attempt S3 I/O. No physical deletion API.

    Callers supply an authenticated account ID, never one from request payloads.
    Public playback uses the application signer, so every replay is charged.
    """

    def __init__(self, ledger, client, signer):
        self.ledger, self.client, self.signer = ledger, client, signer

    def _private(self):
        response = self.client.get_bucket_acl(Bucket=BUCKET)
        owner = response.get("Owner", {}).get("ID")
        grants = response.get("Grants", [])
        if (
            response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            or not owner
            or not grants
            or any(
                g.get("Grantee", {}).get("Type") != "CanonicalUser"
                or g.get("Grantee", {}).get("ID") != owner
                for g in grants
            )
        ):
            raise B2Error("B2 bucket must be private")

    def _inventory(self):
        response = self.client.list_object_versions(Bucket=BUCKET, Prefix=PREFIX, MaxKeys=1000)
        if (
            response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            or response.get("IsTruncated") is not False
            or response.get("DeleteMarkers")
        ):
            raise B2Error("B2 inventory needs reconciliation")
        recorded, seen = self.ledger.inventory(), set()
        for row in response.get("Versions", []):
            obj = recorded.get(row.get("Key"))
            version = row.get("VersionId")
            if (
                obj is None
                or obj.key in seen
                or row.get("Size") != obj.size
                or not isinstance(version, str)
                or not 0 < len(version) <= 1024
                or version == "null"
                or (obj.version is not None and obj.version != version)
            ):
                raise B2Error("Unaccounted B2 inventory")
            seen.add(obj.key)

    def _read(self, obj, byte_range=None):
        expected = obj.size if byte_range is None else byte_range[1] - byte_range[0] + 1
        # Charge verification, playback, seeks and offline downloads BEFORE GET.
        self.ledger.charge(obj.owner, expected)
        params = {"Bucket": BUCKET, "Key": obj.key, "VersionId": obj.version}
        if byte_range is not None:
            start, end = byte_range
            params["Range"] = f"bytes={start}-{end}"
        response = self.client.get_object(**params)
        body = response["Body"]
        try:
            if (
                response.get("VersionId") != obj.version
                or response.get("ContentLength") != expected
                or response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                != (200 if byte_range is None else 206)
            ):
                raise B2Error("B2 response version, status or size differs")
            if (
                byte_range is not None
                and response.get("ContentRange") != f"bytes {start}-{end}/{obj.size}"
            ):
                raise B2Error("B2 ignored byte range")
            output = io.BytesIO()
            deadline = time.monotonic() + 30
            while True:
                if time.monotonic() > deadline:
                    raise B2Error("B2 read deadline exceeded")
                chunk = body.read(min(65536, expected + 1 - output.tell()))
                if not chunk:
                    break
                output.write(chunk)
                if output.tell() > expected:
                    raise B2Error("B2 response exceeds reservation")
            data = output.getvalue()
            if len(data) != expected or (
                byte_range is None and hashlib.sha256(data).hexdigest() != obj.digest
            ):
                raise B2Error("B2 checksum or length differs")
            return data
        finally:
            body.close()

    def upload(self, owner, data, content_type="audio/mpeg"):
        obj = self.ledger.reserve(owner, data, content_type)
        # No retries: a timeout may have stored a version. A new attempt gets a
        # new key and a new retained charge. Never overwrite a previous key.
        try:
            self._private()
            self._inventory()
            response = self.client.put_object(
                Bucket=BUCKET,
                Key=obj.key,
                Body=data,
                ContentLength=obj.size,
                ContentType=obj.content_type,
                CacheControl=CACHE_CONTROL,
                Metadata={"sha256": obj.digest},
            )
            version = response.get("VersionId")
            if (
                not isinstance(version, str)
                or not 0 < len(version) <= 1024
                or version == "null"
                or response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            ):
                raise B2Error("B2 upload completion unknown")
            verified = Object(
                obj.id,
                obj.owner,
                obj.size,
                obj.digest,
                "held",
                version,
                obj.content_type,
            )
            self._read(verified)
            self.ledger.ready(obj, version)
            return obj.id
        except Exception:  # noqa: BLE001 - SDK errors can contain credentials and bearer URLs.
            raise B2Error("B2 upload unconfirmed; allocation retained") from None

    def playback_url(self, owner, object_id, purpose="playback", ttl=60):
        obj = self.ledger.owned(owner, object_id)
        return self.signer.issue(owner, obj, purpose, ttl)

    def content(self, owner, object_id, expires, purpose, signature, range_header=None):
        obj = self.ledger.owned(owner, object_id)
        self.signer.verify(owner, obj, expires, purpose, signature)
        byte_range = parse_range(range_header, obj.size)
        if purpose == "offline" and byte_range is not None:
            raise B2Error("Offline download requires complete verified content")
        try:
            self._private()
            data = self._read(obj, byte_range)
        except Exception:  # noqa: BLE001 - SDK errors can contain credentials and bearer URLs.
            raise B2Error("B2 read unavailable") from None
        headers = {
            "Cache-Control": CACHE_CONTROL,
            "Accept-Ranges": "bytes",
            "Content-Length": str(len(data)),
            "Content-Type": obj.content_type,
        }
        if byte_range is not None:
            headers["Content-Range"] = (
                f"bytes {byte_range[0]}-{byte_range[1]}/{obj.size}"
            )
        return data, 206 if byte_range is not None else 200, headers


def configured_adapter():
    # Deliberately no environment-variable escape hatch in this phase.
    raise B2Error("B2 is disabled; Supabase remains the default")
