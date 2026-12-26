"""Backblaze B2 S3 adapter for account-scoped music objects.

Only explicit injected clients/ledgers are accepted. No credential discovery,
network connection, bootstrap or provider switch occurs on import.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import hmac
import io
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import urlencode

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

BUCKET = "vervfy-aiudio"
REGION = "us-east-005"
ENDPOINT = "https://s3.us-east-005.backblazeb2.com"
PREFIX = "media/"
FOLDER_MARKER = ".bzEmpty"
STORAGE_CEILING = 9_000_000_000  # decimal GB, including all retained attempts
MAX_OBJECT = 64 * 1024 * 1024
MAX_PLAYBACK_RANGE_BYTES = 4 * 1024 * 1024
AUDIO_TYPES = {
    "audio/mpeg",
    "audio/mp4",
    "audio/flac",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/aac",
}
ARTWORK_TYPE = "image/webp"
MAX_ARTWORK_OBJECT = 8 * 1024 * 1024
CACHE_CONTROL = "private, no-store, max-age=0, must-revalidate"
ARTWORK_CACHE_CONTROL = "private, max-age=86400"
B2_PLAYBACK_LEASE_TTL = 900
B2_OFFLINE_LEASE_TTL = 60


def encode_artwork(data):
    """Validate, orient, resize, and encode an artwork image as bounded WebP."""
    if not isinstance(data, bytes) or not 0 < len(data) <= 12 * 1024 * 1024:
        raise B2Error("Artwork upload is too large")
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError

        with Image.open(io.BytesIO(data)) as image:
            if image.format not in ("JPEG", "PNG", "WEBP", "AVIF"):
                raise B2Error("Unsupported artwork format")
            if image.width < 1 or image.height < 1 or image.width * image.height > 20_000_000:
                raise B2Error("Artwork dimensions are too large")
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=82, method=6)
    except B2Error:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise B2Error("Invalid artwork image") from exc
    encoded = output.getvalue()
    if not encoded or len(encoded) > MAX_ARTWORK_OBJECT:
        raise B2Error("Compressed artwork is too large")
    return encoded


class B2Error(RuntimeError):
    pass


class B2UploadNotStarted(B2Error):
    """B2 rejected an upload before an object allocation or network write."""


class B2TrackUnmapped(B2Error):
    """The account has no ready audio mapping for this track."""


class B2ArtworkConflict(B2Error):
    """A newer track edit or artwork revision won publication."""


class B2QuotaError(B2Error):
    """A committed shared storage or bandwidth limit rejected the operation."""


class B2ReconciliationRequired(B2Error):
    """A retained track allocation exists but is not visible through its API."""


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

    @staticmethod
    def _translate_policy_error(exc):
        state = getattr(exc.orig, "sqlstate", None)
        if state == "54000":
            raise B2QuotaError("B2 storage or bandwidth quota reached") from None
        if state == "23505":
            raise B2ReconciliationRequired(
                "Retained track allocation requires reconciliation"
            ) from None
        if state in {"22023", "42501", "55000"}:
            raise B2Error("B2 operation rejected by storage policy") from None
        raise exc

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
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                c.execute(
                    sa.text("SELECT vervfy_b2.reserve_object(:id,:size,:digest,:type)"),
                    {
                        "id": obj.id,
                        "size": obj.size,
                        "digest": obj.digest,
                        "type": content_type,
                    },
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        return obj

    def reserve_track(self, owner, track_id, data, content_type="audio/mpeg"):
        if not isinstance(owner, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,32}", owner
        ):
            raise B2Error("Account context required")
        if not isinstance(track_id, str) or not 0 < len(track_id) <= 64:
            raise B2Error("Track context required")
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
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                c.execute(
                    sa.text(
                        "SELECT vervfy_b2.reserve_track_object(:id,:track,:size,:digest,:type)"
                    ),
                    {
                        "id": obj.id,
                        "track": track_id,
                        "size": obj.size,
                        "digest": obj.digest,
                        "type": content_type,
                    },
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        return obj

    @staticmethod
    def _set_actor(connection, owner):
        connection.execute(
            sa.text("SELECT set_config('app.current_user_id',:owner,true)"),
            {"owner": owner},
        )

    def ready(self, obj, version):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, obj.owner)
                c.execute(
                    sa.text("SELECT vervfy_b2.mark_object_ready(:id,:version)"),
                    {"id": obj.id, "version": version},
                )
        except DBAPIError as exc:
            try:
                existing = self.owned(obj.owner, obj.id)
            except B2Error:
                self._translate_policy_error(exc)
            if (
                existing.state == "ready"
                and existing.size == obj.size
                and existing.digest == obj.digest
                and existing.content_type == obj.content_type
                and existing.version == version
            ):
                return
            self._translate_policy_error(exc)

    def owned(self, owner, object_id):
        try:
            object_id = uuid.UUID(str(object_id))
        except (ValueError, TypeError, AttributeError):
            raise B2Error("Object unavailable") from None
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                row = (
                    c.execute(
                        sa.text("SELECT * FROM vervfy_b2.get_object(:id)"),
                        {"id": object_id},
                    )
                    .mappings()
                    .one_or_none()
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        if row is None:
            raise B2Error("Object unavailable")
        return Object(**row)

    def inventory_match(self, owner, object_id, size, version):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                return c.execute(
                    sa.text("SELECT vervfy_b2.inventory_match(:id,:size,:version)"),
                    {"id": object_id, "size": size, "version": version},
                ).scalar_one()
        except DBAPIError as exc:
            self._translate_policy_error(exc)

    def inventory_matches(self, owner, object_ids, sizes, versions):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                return c.execute(
                    sa.text("""
                        SELECT vervfy_b2.inventory_matches(
                            CAST(:ids AS uuid[]),
                            CAST(:sizes AS bigint[]),
                            CAST(:versions AS text[])
                        )
                    """),
                    {"ids": object_ids, "sizes": sizes, "versions": versions},
                ).scalar_one()
        except DBAPIError as exc:
            self._translate_policy_error(exc)

    def track_object(self, owner, track_id):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                row = (
                    c.execute(
                        sa.text("SELECT * FROM vervfy_b2.get_track_object(:track)"),
                        {"track": track_id},
                    )
                    .mappings()
                    .one_or_none()
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        if row is None:
            raise B2TrackUnmapped("Track audio unavailable")
        return Object(**row)

    def reserve_track_artwork(self, owner, track_id, data):
        if not isinstance(owner, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,32}", owner
        ):
            raise B2Error("Account context required")
        if not isinstance(track_id, str) or not 0 < len(track_id) <= 64:
            raise B2Error("Track context required")
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_ARTWORK_OBJECT:
            raise B2Error("B2 artwork size is invalid")
        obj = Object(
            uuid.uuid4(),
            owner,
            len(data),
            hashlib.sha256(data).hexdigest(),
            "held",
            None,
            ARTWORK_TYPE,
        )
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                c.execute(
                    sa.text(
                        "SELECT vervfy_b2.reserve_track_artwork(:id,:track,:size,:digest,:type)"
                    ),
                    {
                        "id": obj.id,
                        "track": track_id,
                        "size": obj.size,
                        "digest": obj.digest,
                        "type": ARTWORK_TYPE,
                    },
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        return obj

    def publish_artwork(self, obj, version, track_id, expected_version, source):
        """Commit the cover edit and expose its verified mapping together."""
        import storage_lifecycle

        storage_lifecycle.require_storage_writes_enabled()
        with self.engine.begin() as c:
            self._set_actor(c, obj.owner)
            storage_lifecycle.bound_transaction(c)
            updated = c.execute(sa.text("""
                UPDATE public.tracks SET cover_source=:source, has_cover=true,
                    cover_url=NULL, media_version=:new_version
                WHERE user_id=:owner AND id=:track AND media_version=:expected
                RETURNING id
            """), {"owner": obj.owner, "track": track_id, "source": source,
                   "expected": expected_version, "new_version": uuid.uuid4()})
            if updated.scalar_one_or_none() is None:
                return False
            c.execute(sa.text("SELECT vervfy_b2.mark_object_ready(:id,:version)"),
                      {"id": obj.id, "version": version})
            visible = c.execute(sa.text(
                "SELECT id FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track_id}).scalar_one_or_none()
            if visible != obj.id:
                raise B2ArtworkConflict("Artwork was superseded")
        return True

    def publish_artwork_copy(self, obj, version, track_id, expected_version):
        """Attach a verified B2 copy without changing the track's cover fields.

        Recovery must preserve Supabase references and user-selected metadata.
        Bumping media_version is still required so concurrent track edits win.
        """
        import storage_lifecycle

        storage_lifecycle.require_storage_writes_enabled()
        with self.engine.begin() as c:
            self._set_actor(c, obj.owner)
            storage_lifecycle.bound_transaction(c)
            updated = c.execute(sa.text("""
                UPDATE public.tracks SET media_version=:new_version
                WHERE user_id=:owner AND id=:track AND media_version=:expected
                RETURNING id
            """), {"owner": obj.owner, "track": track_id,
                   "expected": expected_version, "new_version": uuid.uuid4()})
            if updated.scalar_one_or_none() is None:
                return False
            c.execute(sa.text("SELECT vervfy_b2.mark_object_ready(:id,:version)"),
                      {"id": obj.id, "version": version})
            visible = c.execute(sa.text(
                "SELECT id FROM vervfy_b2.get_track_artwork(:track)"
            ), {"track": track_id}).scalar_one_or_none()
            if visible != obj.id:
                raise B2ArtworkConflict("Artwork was superseded")
        return True

    def track_artwork(self, owner, track_id):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                row = (
                    c.execute(
                        sa.text("SELECT * FROM vervfy_b2.get_track_artwork(:track)"),
                        {"track": track_id},
                    )
                    .mappings()
                    .one_or_none()
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        if row is None:
            raise B2Error("Track artwork unavailable")
        return Object(**row)

    def existing_track_artwork(self, owner, track_id):
        """Return the current ready artwork mapping, if one is visible."""
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                row = c.execute(
                    sa.text("SELECT * FROM vervfy_b2.get_track_artwork(:track)"),
                    {"track": track_id},
                ).mappings().one_or_none()
        except DBAPIError as exc:
            self._translate_policy_error(exc)
        return Object(**row) if row is not None else None

    def reset_track_artwork(self, owner, track_id):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                c.execute(
                    sa.text("SELECT vervfy_b2.reset_track_artwork(:track)"),
                    {"track": track_id},
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)

    def publish_artwork_tombstone(self, owner, track_id, expected_version):
        """Hide retained artwork only if the track is still the captured version."""
        import storage_lifecycle

        storage_lifecycle.require_storage_writes_enabled()
        with self.engine.begin() as c:
            self._set_actor(c, owner)
            storage_lifecycle.bound_transaction(c)
            c.execute(sa.text("SELECT vervfy_b2.reset_track_artwork_if_version(:track,:version)"),
                      {"track": track_id, "version": expected_version})

    def reset_track_artwork_if_version(self, owner, track_id, expected_version):
        try:
            with self.engine.begin() as c:
                self._set_actor(c, owner)
                c.execute(sa.text(
                    "SELECT vervfy_b2.reset_track_artwork_if_version(:track,:version)"
                ), {"track": track_id, "version": expected_version})
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "40001":
                raise B2ArtworkConflict("Track changed during artwork removal") from None
            self._translate_policy_error(exc)

    def charge(self, owner, count, purpose="playback"):
        if type(count) is not int or not 0 < count <= MAX_OBJECT:
            raise B2Error("Invalid bandwidth reservation")
        if purpose not in {"verification", "playback"}:
            raise B2Error("Invalid bandwidth purpose")
        try:
            with self.engine.begin() as c:
                # DB clock, UTC boundaries, fresh snapshot after the policy lock.
                self._set_actor(c, owner)
                c.execute(
                    sa.text("SELECT vervfy_b2.charge_egress(:bytes,:purpose)"),
                    {"bytes": count, "purpose": purpose},
                )
        except DBAPIError as exc:
            self._translate_policy_error(exc)


@dataclass(frozen=True)
class PlaybackSigner:
    secret: bytes = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.secret, bytes) or len(self.secret) < 32:
            raise B2Error("Dedicated playback signing key required")

    def _mac(self, owner, obj, expires, purpose):
        message = f"b2-v1\n{owner}\n{obj.id}\n{obj.version}\n{expires}\n{purpose}"
        return hmac.new(self.secret, message.encode(), hashlib.sha256).hexdigest()

    def issue(self, owner, obj, purpose="playback", ttl=None):
        maximum_ttl = {
            "playback": B2_PLAYBACK_LEASE_TTL,
            "offline": B2_OFFLINE_LEASE_TTL,
        }.get(purpose)
        if ttl is None and maximum_ttl is not None:
            ttl = maximum_ttl
        if (
            maximum_ttl is None
            or type(ttl) is not int
            or not 1 <= ttl <= maximum_ttl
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
            or purpose not in ("playback", "offline")
            or not now < expires <= now + {
                "playback": B2_PLAYBACK_LEASE_TTL,
                "offline": B2_OFFLINE_LEASE_TTL,
            }[purpose]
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


def parse_range(value, size, max_length=None):
    if value is None:
        return None
    if max_length is not None and (type(max_length) is not int or max_length < 1):
        raise B2RangeError(size)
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
    if max_length is not None and end - start + 1 > max_length:
        if first:
            end = start + max_length - 1
        else:
            start = end - max_length + 1
    return start, end


class B2StorageAdapter:
    """Version-pinned single-attempt S3 I/O. No physical deletion API.

    Callers supply an authenticated account ID, never one from request payloads.
    Public playback uses the application signer, so every replay is charged.
    """

    def __init__(self, ledger, client, signer):
        self.ledger, self.client, self.signer = ledger, client, signer
        self._playback_cache = OrderedDict()
        self._playback_range_cache = OrderedDict()
        self._playback_cache_bytes = 0
        self._playback_cache_lock = threading.Lock()
        self._playback_cache_limit = 64 * 1024 * 1024
        self._playback_cache_epoch = 0

    def clear_playback_cache(self, owner):
        """Drop one account's cached audio and fence any read already in flight."""
        if not isinstance(owner, str) or not owner:
            raise B2Error("Account context required")
        with self._playback_cache_lock:
            self._playback_cache_epoch += 1
            removed = 0
            for key in list(self._playback_cache):
                if key[0] == owner:
                    removed += len(self._playback_cache.pop(key))
            for key in list(self._playback_range_cache):
                if key[0] == owner:
                    removed += len(self._playback_range_cache.pop(key))
            self._playback_cache_bytes -= removed
            return removed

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

    def _inventory(self, owner):
        response = self.client.list_object_versions(
            Bucket=BUCKET, Prefix=PREFIX, MaxKeys=1000
        )
        if (
            response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            or response.get("IsTruncated") is not False
            or response.get("DeleteMarkers")
        ):
            raise B2Error("B2 inventory needs reconciliation")
        seen = set()
        object_ids, sizes, versions = [], [], []
        for row in response.get("Versions", []):
            key = row.get("Key")
            # Backblaze's web console represents an empty folder with a
            # zero-byte .bzEmpty object. It is not media and must not enter
            # the application ledger, but it is harmless to ignore narrowly.
            if (
                isinstance(key, str)
                and key.startswith(PREFIX)
                and key.endswith("/" + FOLDER_MARKER)
                and type(row.get("Size")) is int
                and row["Size"] == 0
            ):
                continue
            version = row.get("VersionId")
            try:
                object_id = uuid.UUID(key.removeprefix(PREFIX))
            except (ValueError, TypeError, AttributeError):
                raise B2Error("Unaccounted B2 inventory") from None
            if (
                key != f"{PREFIX}{object_id}"
                or object_id in seen
                or not isinstance(version, str)
                or not 0 < len(version) <= 1024
                or version == "null"
                or type(row.get("Size")) is not int
                or row["Size"] <= 0
            ):
                raise B2Error("Unaccounted B2 inventory")
            seen.add(object_id)
            object_ids.append(object_id)
            sizes.append(row["Size"])
            versions.append(version)
        if not self.ledger.inventory_matches(owner, object_ids, sizes, versions):
            raise B2Error("Unaccounted B2 inventory")

    def _read(self, obj, byte_range=None, *, purpose="playback"):
        expected = obj.size if byte_range is None else byte_range[1] - byte_range[0] + 1
        cache_key = (obj.owner, obj.id, obj.version)
        cache_epoch = None
        if purpose in {"playback", "offline"}:
            with self._playback_cache_lock:
                cached = self._playback_cache.get(cache_key)
                if cached is not None:
                    self._playback_cache.move_to_end(cache_key)
                    return cached if byte_range is None else cached[byte_range[0]:byte_range[1] + 1]
                if byte_range is not None:
                    range_key = (*cache_key, byte_range[0], byte_range[1])
                    cached_range = self._playback_range_cache.get(range_key)
                    if cached_range is not None:
                        self._playback_range_cache.move_to_end(range_key)
                        return cached_range
                cache_epoch = self._playback_cache_epoch
        # Reserve provider egress before GET. Verification and playback have
        # separate tenant budgets, while the ledger enforces one shared cap.
        charge_purpose = "verification" if purpose == "verification" else "playback"
        self.ledger.charge(obj.owner, expected, charge_purpose)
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
            cacheable_full = purpose in {"playback", "offline"} and byte_range is None
            cacheable_range = purpose == "playback" and byte_range is not None
            if (cacheable_full or cacheable_range) and len(data) <= self._playback_cache_limit:
                with self._playback_cache_lock:
                    if cache_epoch != self._playback_cache_epoch:
                        return data
                    if cacheable_range:
                        range_key = (*cache_key, byte_range[0], byte_range[1])
                        previous = self._playback_range_cache.pop(range_key, None)
                    else:
                        range_key = None
                        previous = self._playback_cache.pop(cache_key, None)
                    if previous is not None:
                        self._playback_cache_bytes -= len(previous)
                    while self._playback_cache_bytes + len(data) > self._playback_cache_limit:
                        if self._playback_range_cache:
                            _, evicted = self._playback_range_cache.popitem(last=False)
                        elif self._playback_cache:
                            _, evicted = self._playback_cache.popitem(last=False)
                        else:
                            break
                        self._playback_cache_bytes -= len(evicted)
                    if self._playback_cache_bytes + len(data) <= self._playback_cache_limit:
                        if cacheable_range:
                            self._playback_range_cache[range_key] = data
                        else:
                            self._playback_cache[cache_key] = data
                        self._playback_cache_bytes += len(data)
            return data
        finally:
            body.close()

    def link_ready_track(self, session, track_id, object_id):
        session.execute(
            sa.text("SELECT vervfy_b2.link_ready_track(:track,:obj)"),
            {"track": track_id, "obj": object_id},
        )

    def upload(self, owner, data, content_type="audio/mpeg", *, _prepared=False):
        return self._upload(
            owner, data, content_type, track_id=None, prepared=_prepared
        )

    def upload_for_track(
        self, owner, track_id, data, content_type="audio/mpeg", *, _prepared=False
    ):
        return self._upload(
            owner, data, content_type, track_id=track_id, prepared=_prepared
        )

    def upload_recording(self, owner, reservation, data):
        """Recover one durable recording allocation without creating another."""
        if (
            reservation.provider_id != "b2"
            or reservation.path is not None
            or reservation.token is not None
            or not isinstance(data, bytes)
            or len(data) != reservation.size
            or hashlib.sha256(data).hexdigest() != reservation.digest
        ):
            raise B2Error("B2 recording allocation mismatch")
        obj = Object(
            reservation.object_id,
            owner,
            reservation.size,
            reservation.digest,
            "held",
            None,
            reservation.content_type,
        )
        version = self._existing_recording_version(obj)
        if version is None:
            version = self._upload_verified(obj, data)
        try:
            self.ledger.ready(obj, version)
        except B2QuotaError:
            raise
        except Exception:  # noqa: BLE001 - readiness errors must not leak driver details.
            raise B2Error("B2 upload unconfirmed; allocation retained") from None
        return obj.id

    def _existing_recording_version(self, obj):
        """Return a single byte-verified version, or None only for true absence."""
        try:
            response = self.client.list_object_versions(
                Bucket=BUCKET, Prefix=obj.key, MaxKeys=3
            )
        except Exception:  # noqa: BLE001 - provider errors may contain secrets.
            raise B2Error("B2 allocation verification failed") from None
        if response.get("IsTruncated"):
            raise B2ReconciliationRequired(
                "B2 recording allocation requires reconciliation"
            )
        versions = [
            item
            for item in response.get("Versions", [])
            if item.get("Key") == obj.key
        ]
        markers = [
            item
            for item in response.get("DeleteMarkers", [])
            if item.get("Key") == obj.key
        ]
        if not versions and not markers:
            return None
        if len(versions) != 1 or markers:
            raise B2ReconciliationRequired(
                "B2 recording allocation requires reconciliation"
            )
        version = versions[0].get("VersionId")
        if (
            not isinstance(version, str)
            or not 0 < len(version) <= 1024
            or version == "null"
            or versions[0].get("Size") != obj.size
        ):
            raise B2ReconciliationRequired(
                "B2 recording allocation requires reconciliation"
            )
        self._read(dataclasses.replace(obj, version=version), purpose="verification")
        return version

    def upload_artwork_for_track(self, owner, track_id, data, *, expected_version, source):
        data = encode_artwork(data)
        self.prepare_upload(owner)
        obj = self.ledger.reserve_track_artwork(owner, track_id, data)
        version = self._upload_verified(obj, data)
        if not self.ledger.publish_artwork(obj, version, track_id, expected_version, source):
            raise B2ArtworkConflict("Track changed during artwork publication")
        return obj.id

    def copy_artwork_for_track(self, owner, track_id, data, *, expected_version):
        """Store an embedded cover as a B2 sidecar while preserving track fields."""
        data = encode_artwork(data)
        self.prepare_upload(owner)
        obj = self.ledger.reserve_track_artwork(owner, track_id, data)
        version = self._upload_verified(obj, data)
        if not self.ledger.publish_artwork_copy(
            obj, version, track_id, expected_version
        ):
            raise B2ArtworkConflict("Track changed during artwork publication")
        return obj.id

    def reset_track_artwork(self, owner, track_id):
        self.ledger.reset_track_artwork(owner, track_id)

    def existing_track_artwork(self, owner, track_id):
        return self.ledger.existing_track_artwork(owner, track_id)

    def publish_artwork_tombstone(self, owner, track_id, expected_version):
        self.ledger.reset_track_artwork_if_version(owner, track_id, expected_version)

    def track_audio_bytes(self, owner, track_id):
        """Read owned B2 audio for embedded-cover recovery; charge full egress."""
        obj = self.ledger.track_object(owner, track_id)
        return self._read(obj, purpose="verification")

    def track_audio_prefix(self, owner, track_id, max_bytes):
        """Read a bounded prefix for embedded-cover lookup; charge verification egress."""
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_OBJECT:
            raise B2Error("Invalid audio prefix size")
        obj = self.ledger.track_object(owner, track_id)
        return self._read(obj, (0, min(max_bytes, obj.size) - 1), purpose="verification")

    def _upload(self, owner, data, content_type, track_id, *, prepared=False):
        # Provider ACL and complete inventory checks happen before quota is
        # committed. These failures are certain to precede object-store writes.
        if not prepared:
            self.prepare_upload(owner)
        try:
            if track_id is None:
                obj = self.ledger.reserve(owner, data, content_type)
            else:
                obj = self.ledger.reserve_track(owner, track_id, data, content_type)
        except B2QuotaError:
            raise
        except B2Error:
            # Reservation failures are known to precede object-store I/O.
            # Once an allocation exists, every failure is potentially ambiguous.
            if prepared:
                raise
            raise B2UploadNotStarted("B2 upload was not started") from None
        version = self._upload_verified(obj, data)
        try:
            self.ledger.ready(obj, version)
        except B2QuotaError:
            raise
        except Exception:  # noqa: BLE001 - readiness failures must not leak driver details.
            raise B2Error("B2 upload unconfirmed; allocation retained") from None
        return obj.id

    def prepare_upload(self, owner):
        """Check the private bucket and accounted inventory before reserving."""
        try:
            self._private()
            self._inventory(owner)
        except B2Error:
            raise B2UploadNotStarted("B2 upload was not started") from None
        except Exception:  # noqa: BLE001 - provider errors may contain secrets.
            raise B2UploadNotStarted("B2 upload was not started") from None

    def _upload_verified(self, obj, data):
        # Ordinary uploads are single-attempt. Recording retries use their
        # persisted allocation and inspect its exact version before writing.
        stage = "PUT"
        try:
            response = self.client.put_object(
                Bucket=BUCKET,
                Key=obj.key,
                Body=data,
                ContentLength=obj.size,
                ContentType=obj.content_type,
                CacheControl=CACHE_CONTROL,
                Metadata={"sha256": obj.digest},
            )
            stage = "version_check"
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
            stage = "read_verification"
            self._read(verified, purpose="verification")
            return version
        except B2QuotaError:
            raise
        except Exception as exc:  # noqa: BLE001 - SDK errors can contain credentials and bearer URLs.
            import sys

            provider_response = getattr(exc, "response", None)
            provider_error = (
                provider_response.get("Error")
                if isinstance(provider_response, dict)
                else None
            )
            provider_code = (
                provider_error.get("Code", "unknown")
                if isinstance(provider_error, dict)
                else "unknown"
            )
            print(
                "B2 diagnostic:",
                stage,
                type(exc).__name__,
                provider_code,
                file=sys.stderr,
            )
            raise B2Error("B2 upload unconfirmed; allocation retained") from None

    def playback_url(self, owner, object_id, purpose="playback", ttl=None):
        obj = self.ledger.owned(owner, object_id)
        return self.signer.issue(owner, obj, purpose, ttl)

    def playback_url_for_track(self, owner, track_id, purpose="playback", ttl=None):
        obj = self.ledger.track_object(owner, track_id)
        return self.signer.issue(owner, obj, purpose, ttl)

    def artwork_content_for_track(self, owner, track_id):
        obj = self.ledger.track_artwork(owner, track_id)
        try:
            self._private()
            data = self._read(obj)
        except B2QuotaError:
            raise
        except Exception:  # noqa: BLE001 - avoid exposing SDK credentials or URLs.
            raise B2Error("B2 artwork unavailable") from None
        return data, {
            "Content-Type": ARTWORK_TYPE,
            "Content-Length": str(len(data)),
            "Cache-Control": ARTWORK_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
        }

    def authorize_external_content(self, owner, object_id, expires, purpose, signature, range_header=None):
        """Authorize one Cloudflare-served read without fetching media here.

        B2-to-Cloudflare transfer is covered by the Bandwidth Alliance. This path
        validates account ownership and the signed lease without consuming the
        direct-egress application ledger.
        """
        obj = self.ledger.owned(owner, object_id)
        self.signer.verify(owner, obj, expires, purpose, signature)
        if purpose not in ("playback", "offline"):
            raise B2Error("External delivery purpose is invalid")
        byte_range = parse_range(
            range_header,
            obj.size,
            max_length=MAX_PLAYBACK_RANGE_BYTES if purpose == "playback" else None,
        )
        if purpose == "offline" and byte_range is not None:
            raise B2Error("Offline delivery requires the complete object")
        expected = obj.size if byte_range is None else byte_range[1] - byte_range[0] + 1
        return {
            "object_id": str(obj.id),
            "version": obj.version,
            "size": obj.size,
            "digest": obj.digest,
            "content_type": obj.content_type,
            "range": list(byte_range) if byte_range is not None else None,
            "content_length": expected,
            "status": 206 if byte_range is not None else 200,
        }

    def content(self, owner, object_id, expires, purpose, signature, range_header=None):
        obj = self.ledger.owned(owner, object_id)
        self.signer.verify(owner, obj, expires, purpose, signature)
        byte_range = parse_range(
            range_header,
            obj.size,
            max_length=MAX_PLAYBACK_RANGE_BYTES if purpose == "playback" else None,
        )
        if purpose == "offline" and byte_range is not None:
            raise B2Error("Offline download requires complete verified content")
        try:
            self._private()
            data = self._read(obj, byte_range, purpose=purpose)
        except B2QuotaError:
            raise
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
    """Build the adapter from explicit secrets only when enabled.

    The default path does not import the SDK, inspect credentials, connect to
    PostgreSQL, or contact B2 when disabled. Eligibility is global and does
    not depend on the legacy account allowlist.
    """
    enabled = os.environ.get("VERVFY_B2_ENABLED", "1")
    if enabled == "0":
        return None
    if enabled != "1":
        raise B2Error("VERVFY_B2_ENABLED must be 0 or 1")

    key_id = os.environ.get("VERVFY_B2_KEY_ID", "")
    application_key = os.environ.get("VERVFY_B2_APPLICATION_KEY", "")
    signing_key = os.environ.get("VERVFY_B2_PLAYBACK_SIGNING_KEY_B64", "")
    if (
        not re.fullmatch(r"[A-Za-z0-9]{1,64}", key_id)
        or not application_key
        or len(application_key) > 128
        or any(ord(char) < 33 or ord(char) > 126 for char in application_key)
        or re.fullmatch(r"[A-Za-z0-9_-]{43}", signing_key) is None
    ):
        raise B2Error("B2 explicit credentials are missing or invalid")
    try:
        signing_secret = base64.urlsafe_b64decode(signing_key + "=")
    except (ValueError, binascii.Error):
        raise B2Error("B2 playback signing key is invalid") from None
    if (
        len(signing_secret) != 32
        or base64.urlsafe_b64encode(signing_secret).decode().rstrip("=") != signing_key
    ):
        raise B2Error("B2 playback signing key must encode exactly 32 bytes")

    client = None
    try:
        from b2_s3 import build_s3_transport
        from database import engine

        client = build_s3_transport(key_id, application_key)
        ledger = PostgresLedger(engine)
        return B2StorageAdapter(ledger, client, PlaybackSigner(signing_secret))
    except B2Error:
        if client is not None:
            with suppress(Exception):
                client.close()
        raise
    except Exception:  # noqa: BLE001 - startup errors must not expose provider details
        if client is not None:
            with suppress(Exception):
                client.close()
        # Never expose SDK, connection, or credential details in startup logs.
        raise B2Error("B2 adapter configuration failed") from None
