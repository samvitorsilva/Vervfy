"""Unit tests for exact-version B2 deletion and its isolated transport."""

from __future__ import annotations

import importlib.util
import uuid
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from b2_deletion_provider import (
    B2DeletionHold,
    B2DeletionProvider,
    B2DeletionRetry,
    B2DeletionTarget,
)
from b2_deletion_s3 import B2DeletionBoundaryError, B2DeletionS3Boundary
from b2_storage import BUCKET, ENDPOINT, B2Error


def target():
    object_id = uuid.uuid4()
    return B2DeletionTarget(
        object_id=object_id,
        object_key=f"media/{object_id}",
        version_id="b2-version-1",
        size=1024,
        digest="a" * 64,
        content_type="audio/mpeg",
    )


def listing(*, versions=(), markers=(), truncated=False, next_key=None, next_version=None, status=200):
    return {
        "ResponseMetadata": {"HTTPStatusCode": status},
        "IsTruncated": truncated,
        "Versions": list(versions),
        "DeleteMarkers": list(markers),
        "NextKeyMarker": next_key,
        "NextVersionIdMarker": next_version,
    }


def version(item, *, version_id=None, size=None, key=None):
    return {
        "Key": key or item.object_key,
        "VersionId": version_id or item.version_id,
        "Size": item.size if size is None else size,
    }


class FakeClient:
    def __init__(self, listings, delete_result=None, delete_error=None):
        self.listings = list(listings)
        self.delete_result = delete_result or {
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "VersionId": "b2-version-1",
        }
        self.delete_error = delete_error
        self.list_calls = []
        self.delete_calls = []

    def list_object_versions(self, **kwargs):
        self.list_calls.append(kwargs)
        result = self.listings.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def delete_object(self, **kwargs):
        self.delete_calls.append(kwargs)
        if self.delete_error is not None:
            raise self.delete_error
        return self.delete_result


class ProviderError(Exception):
    def __init__(self, status=None, code=None):
        super().__init__("synthetic provider error")
        self.response = {}
        if status is not None:
            self.response["ResponseMetadata"] = {"HTTPStatusCode": status}
        if code is not None:
            self.response["Error"] = {"Code": code}


class B2DeletionProviderTests(unittest.TestCase):
    def test_exact_version_is_deleted_and_absence_is_rechecked(self):
        item = target()
        client = FakeClient([
            listing(versions=[version(item)]),
            listing(),
        ])
        self.assertTrue(B2DeletionProvider(client).delete_and_verify(item))
        self.assertEqual(
            client.delete_calls,
            [{"Bucket": BUCKET, "Key": item.object_key, "VersionId": item.version_id}],
        )
        self.assertEqual(len(client.list_calls), 2)
        self.assertEqual(client.list_calls[0]["Prefix"], item.object_key)
        self.assertEqual(client.list_calls[0]["EncodingType"], "url")

    def test_already_absent_is_verified_without_delete(self):
        item = target()
        client = FakeClient([listing()])
        self.assertTrue(B2DeletionProvider(client).delete_and_verify(item))
        self.assertEqual(client.delete_calls, [])

    def test_ambiguous_delete_is_reconciled_as_success_if_absent(self):
        item = target()
        client = FakeClient(
            [listing(versions=[version(item)]), listing()],
            delete_error=TimeoutError("synthetic timeout"),
        )
        self.assertTrue(B2DeletionProvider(client).delete_and_verify(item))

    def test_ambiguous_delete_retries_if_exact_version_remains(self):
        item = target()
        client = FakeClient(
            [listing(versions=[version(item)]), listing(versions=[version(item)])],
            delete_error=TimeoutError("synthetic timeout"),
        )
        with self.assertRaises(B2DeletionRetry):
            B2DeletionProvider(client).delete_and_verify(item)

    def test_additional_version_is_held_without_deletion(self):
        item = target()
        client = FakeClient([
            listing(versions=[
                version(item),
                version(item, version_id="unexpected-version"),
            ])
        ])
        with self.assertRaises(B2DeletionHold) as caught:
            B2DeletionProvider(client).delete_and_verify(item)
        self.assertEqual(caught.exception.reason_code, "unexpected_version")
        self.assertEqual(client.delete_calls, [])

    def test_wrong_version_or_size_is_held(self):
        item = target()
        for row in (
            version(item, version_id="other-version"),
            version(item, size=item.size + 1),
        ):
            with self.subTest(row=row):
                client = FakeClient([listing(versions=[row])])
                with self.assertRaises(B2DeletionHold) as caught:
                    B2DeletionProvider(client).delete_and_verify(item)
                self.assertEqual(caught.exception.reason_code, "unexpected_version")
                self.assertEqual(client.delete_calls, [])

    def test_delete_marker_is_held(self):
        item = target()
        client = FakeClient([
            listing(markers=[{"Key": item.object_key, "VersionId": "marker-1"}])
        ])
        with self.assertRaises(B2DeletionHold) as caught:
            B2DeletionProvider(client).delete_and_verify(item)
        self.assertEqual(caught.exception.reason_code, "unexpected_version")
        self.assertEqual(client.delete_calls, [])

    def test_complete_pagination_is_required(self):
        item = target()
        client = FakeClient([
            listing(
                versions=[version(item)],
                truncated=True,
                next_key=item.object_key,
                next_version="page-marker",
            ),
            listing(),
            listing(),
        ])
        self.assertTrue(B2DeletionProvider(client).delete_and_verify(item))
        self.assertEqual(len(client.list_calls), 3)
        self.assertEqual(client.list_calls[1]["KeyMarker"], item.object_key)
        self.assertEqual(client.list_calls[1]["VersionIdMarker"], "page-marker")
        self.assertEqual(client.list_calls[0]["EncodingType"], "url")
        self.assertEqual(client.list_calls[1]["EncodingType"], "url")

    def test_incomplete_pagination_is_held(self):
        item = target()
        client = FakeClient([
            listing(versions=[version(item)], truncated=True, next_key=None)
        ])
        with self.assertRaises(B2DeletionHold) as caught:
            B2DeletionProvider(client).delete_and_verify(item)
        self.assertEqual(caught.exception.reason_code, "incomplete_listing")
        self.assertEqual(client.delete_calls, [])

    def test_provider_listing_failure_is_retryable(self):
        item = target()
        client = FakeClient([TimeoutError("synthetic timeout")])
        with self.assertRaises(B2DeletionRetry):
            B2DeletionProvider(client).delete_and_verify(item)

    def test_permanent_listing_error_is_held(self):
        item = target()
        for err in (
            ProviderError(status=400),
            ProviderError(status=401),
            ProviderError(status=403),
            ProviderError(status=404),
            ProviderError(status=500, code="AccessDenied"),
            ProviderError(code="NoSuchBucket"),
        ):
            with self.subTest(err=err.response):
                client = FakeClient([err])
                with self.assertRaises(B2DeletionHold) as caught:
                    B2DeletionProvider(client).delete_and_verify(item)
                self.assertEqual(caught.exception.reason_code, "provider_rejected")
                self.assertEqual(client.delete_calls, [])

    def test_permanent_delete_error_reconciles_before_holding(self):
        item = target()
        for err in (
            ProviderError(status=403),
            ProviderError(status=500, code="AccessDenied"),
            ProviderError(code="InvalidArgument"),
        ):
            with self.subTest(err=err.response, absent=True):
                client = FakeClient(
                    [listing(versions=[version(item)]), listing()],
                    delete_error=err,
                )
                self.assertTrue(B2DeletionProvider(client).delete_and_verify(item))

            with self.subTest(err=err.response, absent=False):
                client = FakeClient(
                    [listing(versions=[version(item)]), listing(versions=[version(item)])],
                    delete_error=err,
                )
                with self.assertRaises(B2DeletionHold) as caught:
                    B2DeletionProvider(client).delete_and_verify(item)
                self.assertEqual(caught.exception.reason_code, "provider_rejected")

    def test_bare_404_delete_error_reconciles_or_retries(self):
        item = target()
        client_absent = FakeClient(
            [listing(versions=[version(item)]), listing()],
            delete_error=ProviderError(status=404),
        )
        self.assertTrue(B2DeletionProvider(client_absent).delete_and_verify(item))

        client_present = FakeClient(
            [listing(versions=[version(item)]), listing(versions=[version(item)])],
            delete_error=ProviderError(status=404),
        )
        with self.assertRaises(B2DeletionRetry):
            B2DeletionProvider(client_present).delete_and_verify(item)

    def test_permanent_http_delete_response_reconciles_before_holding(self):
        item = target()
        for status in (400, 401, 403):
            with self.subTest(status=status, absent=True):
                client = FakeClient(
                    [listing(versions=[version(item)]), listing()],
                    delete_result={"ResponseMetadata": {"HTTPStatusCode": status}},
                )
                self.assertTrue(B2DeletionProvider(client).delete_and_verify(item))

            with self.subTest(status=status, absent=False):
                client = FakeClient(
                    [listing(versions=[version(item)]), listing(versions=[version(item)])],
                    delete_result={"ResponseMetadata": {"HTTPStatusCode": status}},
                )
                with self.assertRaises(B2DeletionHold) as caught:
                    B2DeletionProvider(client).delete_and_verify(item)
                self.assertEqual(caught.exception.reason_code, "provider_rejected")

    def test_transient_and_unhashable_provider_errors_retry(self):
        item = target()
        for err in (
            ProviderError(status=429, code="SlowDown"),
            ProviderError(status=503, code=["AccessDenied"]),
            ProviderError(status=500, code={"Code": "AccessDenied"}),
        ):
            with self.subTest(op="list", err=err.response):
                client = FakeClient([err])
                with self.assertRaises(B2DeletionRetry):
                    B2DeletionProvider(client).delete_and_verify(item)

            with self.subTest(op="delete", err=err.response):
                client = FakeClient(
                    [listing(versions=[version(item)]), listing(versions=[version(item)])],
                    delete_error=err,
                )
                with self.assertRaises(B2DeletionRetry):
                    B2DeletionProvider(client).delete_and_verify(item)

    def test_boundary_diagnostic_survives_provider_translation(self):
        item = target()
        boundary_error = B2DeletionBoundaryError("query_scope")
        client = FakeClient([boundary_error])
        with self.assertRaises(B2DeletionHold) as caught:
            B2DeletionProvider(client).delete_and_verify(item)
        self.assertEqual(caught.exception.reason_code, "manual_review")
        self.assertEqual(caught.exception.diagnostic_code, "query_scope")

    def test_boundary_diagnostic_codes_are_fixed_and_type_safe(self):
        for value, expected in (
            ("query_scope", "query_scope"),
            ("not-allowlisted", "operation_scope"),
            ([], "operation_scope"),
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    B2DeletionBoundaryError(value).diagnostic_code,
                    expected,
                )

    def test_b2_error_boundary_holds(self):
        item = target()
        list_client = FakeClient([B2Error("blocked")])
        with self.assertRaises(B2DeletionHold) as caught:
            B2DeletionProvider(list_client).delete_and_verify(item)
        self.assertEqual(caught.exception.reason_code, "manual_review")
        self.assertEqual(list_client.delete_calls, [])

        delete_client = FakeClient(
            [listing(versions=[version(item)])],
            delete_error=B2Error("blocked"),
        )
        with self.assertRaises(B2DeletionHold) as caught:
            B2DeletionProvider(delete_client).delete_and_verify(item)
        self.assertEqual(caught.exception.reason_code, "manual_review")
        self.assertEqual(len(delete_client.list_calls), 1)

    def test_delete_marker_response_is_held(self):
        item = target()
        client = FakeClient(
            [listing(versions=[version(item)])],
            delete_result={
                "ResponseMetadata": {"HTTPStatusCode": 200},
                "VersionId": item.version_id,
                "DeleteMarker": True,
            },
        )
        with self.assertRaises(B2DeletionHold):
            B2DeletionProvider(client).delete_and_verify(item)

    def test_target_identity_and_metadata_are_validated(self):
        item = target()
        with self.assertRaises(B2DeletionHold):
            B2DeletionTarget.validate(
                B2DeletionTarget(
                    item.object_id, "media/not-the-uuid", item.version_id,
                    item.size, item.digest, item.content_type
                )
            )
        with self.assertRaises(B2DeletionHold):
            B2DeletionTarget.validate(
                B2DeletionTarget(
                    item.object_id, item.object_key, "null",
                    item.size, item.digest, item.content_type
                )
            )


class BotocoreDeletionTransportTests(unittest.TestCase):
    @unittest.skipUnless(
        importlib.util.find_spec("boto3"),
        "optional B2 SDK is not installed",
    )
    def test_real_botocore_list_versions_request_passes_boundary(self):
        from b2_deletion_s3 import build_b2_deletion_transport

        item = target()
        client = build_b2_deletion_transport("synthetic-key-id", "synthetic-secret")
        captured = {}

        class StopBeforeNetwork(Exception):
            pass

        def capture_request(request, **kwargs):
            captured["url"] = request.url
            captured["method"] = request.method
            raise StopBeforeNetwork()

        client.meta.events.register("before-send.s3", capture_request)
        with self.assertRaises(StopBeforeNetwork):
            client.list_object_versions(
                Bucket=BUCKET,
                Prefix=item.object_key,
                MaxKeys=1000,
                EncodingType="url",
            )

        self.assertEqual(captured["method"], "GET")
        parts = urlsplit(captured["url"])
        self.assertEqual(parts.scheme + "://" + parts.netloc, ENDPOINT)
        self.assertEqual(parts.path, "/" + BUCKET)
        self.assertEqual(
            sorted(parse_qsl(parts.query, keep_blank_values=True)),
            sorted([
                ("versions", ""),
                ("prefix", item.object_key),
                ("max-keys", "1000"),
                ("encoding-type", "url"),
            ]),
        )


class B2DeletionTransportBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.boundary = B2DeletionS3Boundary()
        self.item = target()

    def model(self, name):
        return SimpleNamespace(name=name)

    def test_allows_only_exact_key_version_listing(self):
        self.boundary.check_scope(
            {"Bucket": BUCKET, "Prefix": self.item.object_key, "MaxKeys": 1000, "EncodingType": "url"},
            self.model("ListObjectVersions"),
        )
        self.boundary.begin_call(self.model("ListObjectVersions"))
        self.boundary.before_send(
            SimpleNamespace(url=ENDPOINT + "/" + BUCKET + "?versions=&prefix="
                    + self.item.object_key + "&max-keys=1000&encoding-type=url",
                method="GET")
        )

    def test_rejects_unapproved_version_listing_encoding(self):
        with self.assertRaises(B2Error):
            self.boundary.check_scope(
                {
                    "Bucket": BUCKET,
                    "Prefix": self.item.object_key,
                    "MaxKeys": 1000,
                    "EncodingType": "xml",
                },
                self.model("ListObjectVersions"),
            )

    def test_rejects_bucket_wide_or_wrong_key_listing(self):
        for prefix in ("media/", "media/other", self.item.object_key + "/child"):
            with self.subTest(prefix=prefix), self.assertRaises(B2Error):
                self.boundary.check_scope(
                    {"Bucket": BUCKET, "Prefix": prefix},
                    self.model("ListObjectVersions"),
                )

    def test_allows_only_version_pinned_delete(self):
        self.boundary.check_scope(
            {
                "Bucket": BUCKET,
                "Key": self.item.object_key,
                "VersionId": self.item.version_id,
            },
            self.model("DeleteObject"),
        )
        self.boundary.begin_call(self.model("DeleteObject"))
        self.boundary.before_send(
            SimpleNamespace(
                url=ENDPOINT + "/" + BUCKET + "/" + self.item.object_key
                    + "?versionId=" + self.item.version_id,
                method="DELETE",
            )
        )

    def test_rejects_unversioned_delete_and_extra_parameters(self):
        invalid = (
            {"Bucket": BUCKET, "Key": self.item.object_key},
            {
                "Bucket": BUCKET,
                "Key": self.item.object_key,
                "VersionId": self.item.version_id,
                "MFA": "unexpected",
            },
            {
                "Bucket": "another-bucket",
                "Key": self.item.object_key,
                "VersionId": self.item.version_id,
            },
        )
        for params in invalid:
            with self.subTest(params=params), self.assertRaises(B2Error):
                self.boundary.check_scope(params, self.model("DeleteObject"))

    def test_rejects_final_url_with_wrong_or_extra_version_query(self):
        self.boundary.check_scope(
            {
                "Bucket": BUCKET,
                "Key": self.item.object_key,
                "VersionId": self.item.version_id,
            },
            self.model("DeleteObject"),
        )
        self.boundary.begin_call(self.model("DeleteObject"))
        for query in (
            "?versionId=another-version",
            "?versionId=" + self.item.version_id + "&another=value",
            "",
        ):
            with self.subTest(query=query), self.assertRaises(B2Error):
                self.boundary.before_send(
                    SimpleNamespace(
                        url=ENDPOINT + "/" + BUCKET + "/" + self.item.object_key + query,
                        method="DELETE",
                    )
                )

    def test_allows_s3_bare_versions_subresource(self):
        self.boundary.check_scope(
            {"Bucket": BUCKET, "Prefix": self.item.object_key, "MaxKeys": 1000, "EncodingType": "url"},
            self.model("ListObjectVersions"),
        )
        self.boundary.begin_call(self.model("ListObjectVersions"))
        self.boundary.before_send(
            SimpleNamespace(
                url=ENDPOINT + "/" + BUCKET + "?versions&prefix="
                    + self.item.object_key + "&max-keys=1000&encoding-type=url",
                method="GET",
            )
        )

    def test_rejects_final_url_with_wrong_listing_prefix(self):
        self.boundary.check_scope(
            {"Bucket": BUCKET, "Prefix": self.item.object_key, "MaxKeys": 1000, "EncodingType": "url"},
            self.model("ListObjectVersions"),
        )
        self.boundary.begin_call(self.model("ListObjectVersions"))
        with self.assertRaises(B2Error):
            self.boundary.before_send(
                SimpleNamespace(
                    url=ENDPOINT + "/" + BUCKET + "?versions=&prefix=media%2Fother&max-keys=1000&encoding-type=url",
                    method="GET",
                )
            )

    def test_rejects_other_operations_and_endpoint_escape(self):
        with self.assertRaises(B2Error):
            self.boundary.begin_call(self.model("PutObject"))
        self.boundary.begin_call(self.model("DeleteObject"))
        with self.assertRaises(B2Error):
            self.boundary.before_send(
                SimpleNamespace(
                    url="https://example.invalid/" + BUCKET + "/" + self.item.object_key,
                    method="DELETE",
                )
            )


if __name__ == "__main__":
    unittest.main()
