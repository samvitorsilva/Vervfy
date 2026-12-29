"""B2-only, exact-object deletion transport.

This is deliberately not an extension of b2_s3.S3Boundary. It is constructed
only by the dedicated deletion worker using a separately scoped B2 app key.
"""

from __future__ import annotations

import re
import threading
from urllib.parse import parse_qsl, unquote, urlsplit

from b2_storage import BUCKET, ENDPOINT, PREFIX, REGION, B2Error


_OBJECT_KEY = re.compile(
    r"^media/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _valid_version(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 1024
        and value != "null"
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def build_b2_deletion_transport(access_key_id: str, secret_access_key: str):
    """Build an explicit-credential client limited to exact-version deletion."""
    if not isinstance(access_key_id, str) or not access_key_id:
        raise B2Error("Dedicated B2 deletion credentials are required")
    if not isinstance(secret_access_key, str) or not secret_access_key:
        raise B2Error("Dedicated B2 deletion credentials are required")

    import boto3
    from botocore.config import Config

    client = boto3.session.Session(
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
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
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    boundary = B2DeletionS3Boundary()
    client.meta.events.register("before-parameter-build.s3", boundary.check_scope)
    client.meta.events.register("before-call.s3", boundary.begin_call)
    client.meta.events.register("before-send.s3", boundary.before_send)
    return client


class B2DeletionS3Boundary:
    """Allow only a version listing or deletion for one canonical media key."""

    def __init__(self):
        self.state = threading.local()

    def check_scope(self, params, model, **kwargs):
        if params.get("Bucket") != BUCKET:
            raise B2Error("B2 deletion bucket escape blocked")

        if model.name == "ListObjectVersions":
            key = params.get("Prefix")
            if not isinstance(key, str) or _OBJECT_KEY.fullmatch(key) is None:
                raise B2Error("B2 deletion requires one canonical object key")
            if set(params) - {"Bucket", "Prefix", "MaxKeys", "KeyMarker", "VersionIdMarker", "EncodingType"}:
                raise B2Error("Unexpected B2 version-list parameters")
            if params.get("EncodingType") != "url":
                raise B2Error("B2 version-list encoding type is not approved")
            max_keys = params.get("MaxKeys", 1000)
            if type(max_keys) is not int or not 1 <= max_keys <= 1000:
                raise B2Error("B2 version-list page size is outside the limit")
            key_marker = params.get("KeyMarker")
            version_marker = params.get("VersionIdMarker")
            if key_marker is not None and (
                key_marker != key or not _valid_version(version_marker)
            ):
                raise B2Error("B2 pagination marker escaped the exact object key")
            if key_marker is None and version_marker is not None:
                raise B2Error("B2 version marker requires its exact key marker")
            expected_query = [
                ("versions", ""),
                ("prefix", key),
                ("max-keys", str(max_keys)),
                ("encoding-type", "url"),
            ]
            if key_marker is not None:
                expected_query.extend([
                    ("key-marker", key_marker),
                    ("version-id-marker", version_marker),
                ])
            self.state.expected_query = sorted(expected_query)
            self.state.expected_key = key
            return

        if model.name == "DeleteObject":
            key = params.get("Key")
            version_id = params.get("VersionId")
            if (
                not isinstance(key, str)
                or _OBJECT_KEY.fullmatch(key) is None
                or not _valid_version(version_id)
            ):
                raise B2Error("B2 deletion requires one exact object version")
            if set(params) - {"Bucket", "Key", "VersionId"}:
                raise B2Error("Unexpected B2 deletion parameters")
            self.state.expected_query = [("versionId", version_id)]
            self.state.expected_key = key
            self.state.expected_version = version_id
            return

        raise B2Error("B2 deletion operation is blocked")

    def begin_call(self, model, **kwargs):
        if model.name not in {"ListObjectVersions", "DeleteObject"}:
            raise B2Error("B2 deletion operation is blocked")
        self.state.operation = model.name
        self.state.sends = 0

    def before_send(self, request, **kwargs):
        parts = urlsplit(request.url)
        path = unquote(parts.path)
        operation = getattr(self.state, "operation", None)
        if operation == "ListObjectVersions":
            expected_path = f"/{BUCKET}"
            expected_method = "GET"
        elif operation == "DeleteObject":
            expected_path = None
            expected_method = "DELETE"
        else:
            raise B2Error("B2 deletion request has no approved operation")

        if operation == "DeleteObject":
            prefix = f"/{BUCKET}/{PREFIX}"
            if not path.startswith(prefix) or _OBJECT_KEY.fullmatch(path[len(f"/{BUCKET}/"):]) is None:
                raise B2Error("B2 deletion URL escaped the exact media prefix")
        elif path != expected_path:
            raise B2Error("B2 version-list URL escaped the bucket endpoint")

        if (
            f"{parts.scheme}://{parts.netloc}" != ENDPOINT
            or parts.username
            or parts.password
            or request.method != expected_method
        ):
            raise B2Error("B2 deletion endpoint or HTTP method mismatch")

        try:
            actual_query = sorted(
                parse_qsl(parts.query, keep_blank_values=True)
            )
        except ValueError:
            raise B2Error("B2 deletion request has a malformed query") from None
        if actual_query != getattr(self.state, "expected_query", None):
            raise B2Error("B2 deletion request query differs from approved parameters")
        if operation == "DeleteObject":
            if path != f"/{BUCKET}/{self.state.expected_key}":
                raise B2Error("B2 deletion URL does not match the exact object key")

        self.state.sends = getattr(self.state, "sends", 0) + 1
        if self.state.sends != 1:
            raise B2Error("B2 deletion retries and redirects are blocked")
