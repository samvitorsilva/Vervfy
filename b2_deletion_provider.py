"""Exact-version B2 deletion and independent absence verification.

This module is intentionally separate from the playback/upload S3 boundary.
It accepts only one ledger-pinned media object at a time and never performs
bucket-wide inventory or unversioned deletion.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from b2_storage import AUDIO_TYPES, BUCKET, MAX_OBJECT, PREFIX, B2Error
from b2_deletion_s3 import B2DeletionBoundaryError


class B2DeletionHold(B2Error):
    """Provider state is unexpected or incomplete; require manual reconciliation."""

    ALLOWED_REASON_CODES = frozenset({
        "provider_rejected",
        "unexpected_version",
        "incomplete_listing",
        "identity_mismatch",
        "manual_review",
    })

    def __init__(self, message: str, *, reason_code: str = "manual_review", diagnostic_code: str | None = None):
        if not isinstance(reason_code, str) or reason_code not in self.ALLOWED_REASON_CODES:
            reason_code = "manual_review"
        super().__init__(message)
        self.reason_code = reason_code
        self.diagnostic_code = (
            diagnostic_code
            if isinstance(diagnostic_code, str)
            and diagnostic_code in B2DeletionBoundaryError.ALLOWED_DIAGNOSTIC_CODES
            else None
        )


class B2DeletionRetry(B2Error):
    """A transient or ambiguous provider operation must be retried safely."""


@dataclass(frozen=True)
class B2DeletionTarget:
    object_id: uuid.UUID
    object_key: str
    version_id: str
    size: int
    digest: str
    content_type: str

    @classmethod
    def validate(cls, value: "B2DeletionTarget") -> "B2DeletionTarget":
        if not isinstance(value, cls):
            raise B2DeletionHold("Invalid B2 deletion target", reason_code="identity_mismatch")
        if not isinstance(value.object_id, uuid.UUID):
            raise B2DeletionHold("Invalid B2 object identity", reason_code="identity_mismatch")
        expected_key = f"{PREFIX}{value.object_id}"
        if value.object_key != expected_key:
            raise B2DeletionHold("B2 object key does not match its ledger identity", reason_code="identity_mismatch")
        if (
            not isinstance(value.version_id, str)
            or not 0 < len(value.version_id) <= 1024
            or value.version_id == "null"
            or any(ord(char) < 32 or ord(char) == 127 for char in value.version_id)
        ):
            raise B2DeletionHold("B2 provider version is not pinned", reason_code="identity_mismatch")
        if type(value.size) is not int or not 0 < value.size <= MAX_OBJECT:
            raise B2DeletionHold("B2 object size is outside the ledger limit", reason_code="identity_mismatch")
        if not isinstance(value.digest, str) or re.fullmatch(r"[a-f0-9]{64}", value.digest) is None:
            raise B2DeletionHold("B2 object digest is invalid", reason_code="identity_mismatch")
        if not isinstance(value.content_type, str) or value.content_type not in AUDIO_TYPES | {
            "image/jpeg", "image/png", "image/webp", "image/avif"
        }:
            raise B2DeletionHold("B2 object content type is unsupported", reason_code="identity_mismatch")
        return value


class B2DeletionProvider:
    """Delete only the exact recorded version, then independently verify absence."""

    MAX_PAGES = 20
    PAGE_SIZE = 1000

    def __init__(self, client):
        if client is None:
            raise B2DeletionHold("An explicitly configured B2 deletion client is required")
        self.client = client

    @staticmethod
    def _valid_version(value):
        return (
            isinstance(value, str)
            and 0 < len(value) <= 1024
            and value != "null"
            and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        )

    @staticmethod
    def _http_status(response):
        metadata = response.get("ResponseMetadata")
        return metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None

    @classmethod
    def _permanent_provider_error(cls, exc, *, include_not_found=False):
        response = getattr(exc, "response", None)
        if not isinstance(response, dict):
            return False
        status = cls._http_status(response)
        error = response.get("Error")
        code = error.get("Code") if isinstance(error, dict) else None
        permanent_codes = {
            "AccessDenied",
            "InvalidAccessKeyId",
            "SignatureDoesNotMatch",
            "NoSuchBucket",
            "InvalidArgument",
            "MalformedXML",
        }
        return (
            status in ({400, 401, 403, 404} if include_not_found else {400, 401, 403})
            or (isinstance(code, str) and code in permanent_codes)
        )

    def _list_all_versions(self, target: B2DeletionTarget):
        versions = []
        seen_versions = set()
        seen_markers = set()
        key_marker = None
        version_marker = None

        for _page in range(self.MAX_PAGES):
            params = {
                "Bucket": BUCKET,
                "Prefix": target.object_key,
                "MaxKeys": self.PAGE_SIZE,
                "EncodingType": "url",
            }
            if key_marker is not None:
                params["KeyMarker"] = key_marker
                params["VersionIdMarker"] = version_marker
            try:
                response = self.client.list_object_versions(**params)
            except B2DeletionBoundaryError as exc:
                raise B2DeletionHold(
                    "B2 version listing was blocked by the deletion boundary",
                    diagnostic_code=exc.diagnostic_code,
                ) from None
            except B2Error:
                raise B2DeletionHold("B2 version listing was blocked by the deletion boundary") from None
            except Exception as exc:
                if self._permanent_provider_error(exc, include_not_found=True):
                    raise B2DeletionHold("B2 rejected the version listing", reason_code="provider_rejected") from None
                raise B2DeletionRetry("B2 version listing failed") from None

            if (
                not isinstance(response, dict)
                or self._http_status(response) != 200
                or type(response.get("IsTruncated")) is not bool
            ):
                raise B2DeletionRetry("B2 version listing was not confirmed")

            page_versions = response.get("Versions", [])
            delete_markers = response.get("DeleteMarkers", [])
            if not isinstance(page_versions, list) or not isinstance(delete_markers, list):
                raise B2DeletionHold("B2 version listing returned an invalid shape", reason_code="manual_review")

            if delete_markers:
                for marker in delete_markers:
                    if not isinstance(marker, dict) or marker.get("Key") != target.object_key:
                        raise B2DeletionHold("B2 listing contains an unexpected delete marker", reason_code="unexpected_version")
                raise B2DeletionHold("B2 object has a delete marker requiring reconciliation", reason_code="unexpected_version")

            for row in page_versions:
                if not isinstance(row, dict) or row.get("Key") != target.object_key:
                    raise B2DeletionHold("B2 listing contains an unexpected object key", reason_code="unexpected_version")
                version_id = row.get("VersionId")
                size = row.get("Size")
                if (
                    not self._valid_version(version_id)
                    or type(size) is not int
                    or size <= 0
                    or version_id in seen_versions
                ):
                    raise B2DeletionHold("B2 listing contains malformed or duplicate versions", reason_code="unexpected_version")
                seen_versions.add(version_id)
                versions.append((version_id, size))

            if response["IsTruncated"] is False:
                return versions

            next_key = response.get("NextKeyMarker")
            next_version = response.get("NextVersionIdMarker")
            if next_key != target.object_key or not self._valid_version(next_version):
                raise B2DeletionHold("B2 pagination markers are incomplete or out of scope", reason_code="incomplete_listing")
            marker_pair = (next_key, next_version)
            if marker_pair in seen_markers:
                raise B2DeletionHold("B2 pagination markers repeated", reason_code="incomplete_listing")
            seen_markers.add(marker_pair)
            key_marker, version_marker = marker_pair

        raise B2DeletionHold("B2 version listing exceeded the pagination safety limit", reason_code="incomplete_listing")

    def _classify_versions(self, target: B2DeletionTarget, versions):
        if not versions:
            return "absent"
        if len(versions) != 1:
            raise B2DeletionHold("B2 object has unexpected additional versions", reason_code="unexpected_version")
        version_id, size = versions[0]
        if version_id != target.version_id or size != target.size:
            raise B2DeletionHold("B2 version or size differs from the deletion ledger", reason_code="unexpected_version")
        return "expected"

    def delete_and_verify(self, raw_target: B2DeletionTarget) -> bool:
        target = B2DeletionTarget.validate(raw_target)
        initial = self._classify_versions(target, self._list_all_versions(target))
        if initial == "absent":
            # A prior ambiguous attempt may already have permanently removed it.
            return True

        response = None
        permanent_delete_error = False
        try:
            response = self.client.delete_object(
                Bucket=BUCKET,
                Key=target.object_key,
                VersionId=target.version_id,
            )
        except B2DeletionBoundaryError as exc:
            raise B2DeletionHold(
                "B2 deletion was blocked by the deletion boundary",
                diagnostic_code=exc.diagnostic_code,
            ) from None
        except B2Error:
            raise B2DeletionHold("B2 deletion was blocked by the deletion boundary") from None
        except Exception as exc:
            # Do not assume failure or success after a lost response. Reconcile
            # with a fresh complete version listing below.
            permanent_delete_error = self._permanent_provider_error(exc)

        if response is not None:
            if (
                not isinstance(response, dict)
                or self._http_status(response) != 200
            ):
                if isinstance(response, dict) and self._http_status(response) in {400, 401, 403}:
                    permanent_delete_error = True
                response = None
            elif response.get("DeleteMarker") is True:
                raise B2DeletionHold("B2 returned a delete marker instead of version deletion", reason_code="unexpected_version")
            elif response.get("VersionId") not in (None, target.version_id):
                raise B2DeletionHold("B2 acknowledged deletion of a different version", reason_code="unexpected_version")

        remaining = self._classify_versions(target, self._list_all_versions(target))
        if remaining == "absent":
            return True
        if permanent_delete_error:
            raise B2DeletionHold("B2 rejected exact-version deletion", reason_code="provider_rejected")
        if response is None:
            raise B2DeletionRetry("B2 deletion outcome remains ambiguous")
        raise B2DeletionRetry("B2 still reports the recorded object version")
