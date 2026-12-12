"""Narrow Backblaze B2 Native API transport.

Only the operations required by Vervfy are exposed. Requests never follow
redirects, credentials are never placed in URLs, and provider-returned hosts
are validated before use.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from urllib.parse import quote, urlsplit

import httpx

from b2_storage import BUCKET, PREFIX, B2Error

_API_ORIGIN = "https://api.backblazeb2.com"
_API_VERSION = "v4"
_REQUIRED_CAPABILITIES = frozenset(
    {"listBuckets", "listFiles", "readFiles", "writeFiles"}
)
_KEY_ID_RE = re.compile(r"[A-Za-z0-9]{1,64}")
_OBJECT_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _https_url(
    value: str, *, path_prefix: str | None = None, allow_upload_pod: bool = False
) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise B2Error("Invalid B2 service URL")
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or not host
        or not (
            host == "backblazeb2.com"
            or host.endswith(".backblazeb2.com")
            or (
                allow_upload_pod
                and host.startswith("pod-")
                and host.endswith(".backblaze.com")
                and parts.path.startswith("/b2api/v4/b2_upload_file")
            )
        )
        or parts.username
        or parts.password
        or parts.fragment
        or (parts.port not in (None, 443))
        or (path_prefix is not None and not parts.path.startswith(path_prefix))
    ):
        raise B2Error("B2 service URL is outside the approved boundary")
    return value


class NativeB2Transport:
    """Small synchronous client for Vervfy's bucket-scoped B2 operations."""

    def __init__(self, key_id: str, application_key: str, bucket_id: str,
                 *, client: httpx.Client | None = None):
        if (
            not isinstance(key_id, str)
            or not _KEY_ID_RE.fullmatch(key_id)
            or not isinstance(application_key, str)
            or not application_key
            or len(application_key) > 128
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in application_key)
            or not isinstance(bucket_id, str)
            or not re.fullmatch(r"[A-Za-z0-9]{20,64}", bucket_id)
        ):
            raise B2Error("Explicit B2 credentials and bucket ID required")
        self.bucket_id = bucket_id
        self.native_api = True
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(connect=3, read=30, write=30, pool=3),
            follow_redirects=False,
            trust_env=False,
        )
        self._owns_client = client is None
        self._auth_token = None
        self._api_url = None
        self._download_url = None
        self._upload_url = None
        self._upload_token = None
        try:
            self._authorize(key_id, application_key)
        except Exception:
            if self._owns_client:
                self._client.close()
            raise

    def close(self):
        if self._owns_client:
            self._client.close()

    def _request(self, method, url, *, headers=None, params=None, content=None):
        _https_url(url, allow_upload_pod=(url == getattr(self, "_upload_url", None)))
        try:
            response = self._client.request(
                method, url, headers=headers, params=params, content=content,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise B2Error("B2 request failed") from None
        if response.is_redirect:
            response.close()
            raise B2Error("B2 redirects are blocked")
        if response.status_code < 200 or response.status_code >= 300:
            response.close()
            raise B2Error("B2 request was not confirmed")
        return response

    def _api(self, operation):
        if not re.fullmatch(r"b2_[a-z_]+", operation) or not self._api_url:
            raise B2Error("Invalid B2 operation")
        return f"{self._api_url}/b2api/{_API_VERSION}/{operation}"

    def _json(self, operation, *, body):
        if not isinstance(body, dict):
            raise B2Error("Invalid B2 request")
        response = self._request(
            "POST",
            self._api(operation),
            headers={
                "Authorization": self._auth_token,
                "Content-Type": "application/json",
            },
            content=json.dumps(body, separators=(",", ":")),
        )
        try:
            result = response.json()
        except ValueError:
            raise B2Error("Invalid B2 response") from None
        if not isinstance(result, dict):
            raise B2Error("Invalid B2 response")
        return result

    def _authorize(self, key_id, application_key):
        basic = base64.b64encode(
            f"{key_id}:{application_key}".encode("ascii")
        ).decode("ascii")
        response = self._request(
            "GET",
            f"{_API_ORIGIN}/b2api/{_API_VERSION}/b2_authorize_account",
            headers={"Authorization": f"Basic {basic}"},
        )
        try:
            result = response.json()
            storage = result["apiInfo"]["storageApi"]
            allowed = storage["allowed"]
            api_url = _https_url(storage["apiUrl"])
            download_url = _https_url(storage["downloadUrl"])
            token = storage["authorizationToken"]
            raw_capabilities = allowed["capabilities"]
            if not isinstance(raw_capabilities, list) or not all(
                isinstance(item, str) for item in raw_capabilities
            ):
                raise TypeError
            capabilities = set(raw_capabilities)
            allowed_buckets = allowed["buckets"]
        except (ValueError, KeyError, TypeError):
            raise B2Error("B2 authorization response is invalid") from None
        if (
            not isinstance(token, str)
            or not token
            or not _REQUIRED_CAPABILITIES.issubset(capabilities)
            or not isinstance(allowed_buckets, list)
            or len(allowed_buckets) != 1
            or not isinstance(allowed_buckets[0], dict)
            or allowed_buckets[0].get("id") != self.bucket_id
            or allowed_buckets[0].get("name") != BUCKET
            or allowed.get("namePrefix") != PREFIX
        ):
            raise B2Error("B2 key scope or capabilities are insufficient")
        self._api_url = api_url
        self._download_url = download_url
        self._auth_token = token

    def private_bucket(self):
        result = self._json(
            "b2_list_buckets",
            body={"bucketId": self.bucket_id},
        )
        buckets = result.get("buckets")
        if not isinstance(buckets, list) or len(buckets) != 1:
            raise B2Error("B2 bucket identity could not be confirmed")
        bucket = buckets[0]
        if (
            bucket.get("bucketId") != self.bucket_id
            or bucket.get("bucketName") != BUCKET
            or bucket.get("bucketType") != "allPrivate"
        ):
            raise B2Error("B2 bucket must be private")
        return True

    def list_versions(self):
        rows = []
        # Preserve the old fail-closed 1000-row inventory ceiling. We do not
        # silently validate a partial inventory or accept an unbounded scan.
        result = self._json(
            "b2_list_file_versions",
            body={"bucketId": self.bucket_id, "prefix": PREFIX,
                  "maxFileCount": 1000},
        )
        versions = result.get("files")
        if not isinstance(versions, list) or len(versions) > 1000:
            raise B2Error("B2 inventory needs reconciliation")
        rows.extend(versions)
        if result.get("nextFileName") or result.get("nextFileId"):
            raise B2Error("B2 inventory needs reconciliation")
        return rows

    def put_object(self, *, key: str, data: bytes, content_type: str,
                   cache_control: str, sha256: str):
        if (
            not isinstance(key, str)
            or not key.startswith(PREFIX)
            or not _OBJECT_RE.fullmatch(key[len(PREFIX):])
            or not isinstance(data, bytes)
            or not data
            or len(data) > 64 * 1024 * 1024
            or hashlib.sha256(data).hexdigest() != sha256
        ):
            raise B2Error("Invalid B2 upload object")
        if self._upload_url is None or self._upload_token is None:
            target = self._json(
                "b2_get_upload_url", body={"bucketId": self.bucket_id}
            )
            self._upload_url = _https_url(
                target.get("uploadUrl"), allow_upload_pod=True
            )
            self._upload_token = target.get("authorizationToken")
        if not isinstance(self._upload_token, str) or not self._upload_token:
            raise B2Error("B2 upload authorization is invalid")
        headers = {
            "Authorization": self._upload_token,
            "X-Bz-File-Name": quote(key, safe="/"),
            "Content-Type": content_type,
            "Content-Length": str(len(data)),
            "X-Bz-Content-Sha1": hashlib.sha1(data).hexdigest(),
            "X-Bz-Info-sha256": sha256,
            "X-Bz-Info-b2-cache-control": quote(cache_control, safe=""),
        }
        try:
            response = self._request(
                "POST", self._upload_url, headers=headers, content=data
            )
            try:
                result = response.json()
            except ValueError:
                raise B2Error("B2 upload response is invalid") from None
            if (
                not isinstance(result, dict)
                or result.get("bucketId") != self.bucket_id
                or result.get("fileName") != key
                or result.get("contentLength") != len(data)
                or result.get("contentSha1") != hashlib.sha1(data).hexdigest()
                or not isinstance(result.get("fileId"), str)
                or not result["fileId"]
            ):
                raise B2Error("B2 upload checksum or identity differs")
            return result
        finally:
            # Upload URLs are single-attempt credentials, even after ambiguous
            # failures. The next operation must obtain a fresh URL explicitly.
            self._upload_url = self._upload_token = None

    def get_object(self, *, file_id: str, byte_range: tuple[int, int] | None = None):
        if not isinstance(file_id, str) or not file_id or len(file_id) > 1024:
            raise B2Error("Invalid B2 file ID")
        url = f"{self._download_url}/b2api/{_API_VERSION}/b2_download_file_by_id"
        headers = {"Authorization": self._auth_token}
        if byte_range is not None:
            start, end = byte_range
            if type(start) is not int or type(end) is not int or start < 0 or end < start:
                raise B2Error("Invalid B2 byte range")
            headers["Range"] = f"bytes={start}-{end}"
        response = self._request(
            "GET", url, headers=headers, params={"fileId": file_id}
        )
        return response

    def close_response(self, response):
        response.close()


def build_native_transport(key_id: str, application_key: str, bucket_id: str):
    return NativeB2Transport(key_id, application_key, bucket_id)
