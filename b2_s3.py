"""Optional SigV4 S3 transport; never constructed by application startup."""

from __future__ import annotations

import re
import threading
from urllib.parse import urlsplit

from b2_storage import BUCKET, ENDPOINT, PREFIX, REGION, B2Error


def build_s3_transport(access_key_id: str, secret_access_key: str):
    """Explicit bucket-scoped credentials only; no AWS credential chain/IMDS.

    Optional dependencies are isolated in requirements-b2.lock. Construction does
    not contact B2. No default client is created, cached, or wired to dispatch.
    """
    if not access_key_id or not secret_access_key:
        raise B2Error("Explicit B2 application key required")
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
    boundary = S3Boundary()
    client.meta.events.register("before-parameter-build.s3", boundary.check_scope)
    client.meta.events.register("before-call.s3", boundary.begin_call)
    client.meta.events.register("before-send.s3", boundary.before_send)
    return client


class S3Boundary:
    def __init__(self):
        self.state = threading.local()

    def check_scope(self, params, model, **kwargs):
        if params.get("Bucket") != BUCKET:
            raise B2Error("B2 bucket escape blocked")
        if model.name == "ListObjectVersions":
            prefix = params.get("Prefix", "")
            if prefix != PREFIX and not re.fullmatch(
                r"media/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                prefix,
            ):
                raise B2Error("B2 inventory prefix required")
        if model.name in {"PutObject", "GetObject"}:
            key = params.get("Key", "")
            if not key.startswith(PREFIX) or not all(
                re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part)
                for part in key[len(PREFIX) :].split("/")
            ):
                raise B2Error("B2 object prefix required")

    def begin_call(self, model, **kwargs):
        if model.name not in {
            "GetBucketAcl",
            "ListObjectVersions",
            "PutObject",
            "GetObject",
        }:
            raise B2Error("B2 operation is blocked")
        self.state.sends = 0

    def before_send(self, request, **kwargs):
        parts = urlsplit(request.url)
        if (
            f"{parts.scheme}://{parts.netloc}" != ENDPOINT
            or not (parts.path == f"/{BUCKET}" or parts.path.startswith(f"/{BUCKET}/"))
            or parts.username
            or parts.password
        ):
            raise B2Error("B2 endpoint escape blocked")
        self.state.sends = getattr(self.state, "sends", 0) + 1
        if self.state.sends != 1:
            raise B2Error("B2 retries and redirects are blocked")
