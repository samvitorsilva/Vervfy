"""Optional SDK tests: Stubber and local request events, no network calls."""

import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

try:
    from botocore.stub import Stubber
except ImportError:
    Stubber = None

from b2_s3 import S3Boundary, build_s3_transport
from b2_storage import BUCKET, ENDPOINT, REGION, B2Error


@unittest.skipIf(Stubber is None, "Optional B2 SDK: install requirements-b2.lock")
class B2S3TransportTests(unittest.TestCase):
    def setUp(self):
        self.client = build_s3_transport("synthetic-key", "synthetic-secret")
        self.addCleanup(self.client.close)

    def test_explicit_destination_sigv4_timeouts_and_no_retries(self):
        config = self.client.meta.config
        self.assertEqual(self.client.meta.endpoint_url, ENDPOINT)
        self.assertEqual(self.client.meta.region_name, REGION)
        self.assertEqual(config.signature_version, "s3v4")
        self.assertEqual(config.retries["total_max_attempts"], 1)
        self.assertEqual(config.connect_timeout, 3)
        self.assertEqual(config.read_timeout, 5)
        self.assertEqual(config.proxies, {})
        with self.assertRaises(B2Error):
            build_s3_transport("", "")

    def test_version_and_range_use_actual_sdk_parameter_model(self):
        with Stubber(self.client) as stub:
            stub.add_response(
                "get_object",
                {
                    "Body": io.BytesIO(b"ab"),
                    "VersionId": "v1",
                    "ContentLength": 2,
                    "ContentRange": "bytes 0-1/8",
                    "ResponseMetadata": {"HTTPStatusCode": 206},
                },
                {
                    "Bucket": BUCKET,
                    "Key": "validation/test",
                    "VersionId": "v1",
                    "Range": "bytes=0-1",
                },
            )
            result = self.client.get_object(
                Bucket=BUCKET, Key="validation/test", VersionId="v1", Range="bytes=0-1"
            )
            self.assertEqual(result["Body"].read(), b"ab")
            result["Body"].close()
            stub.assert_no_pending_responses()

    def test_retry_redirect_and_physical_deletion_events_are_blocked(self):
        boundary = S3Boundary()
        boundary.begin_call(SimpleNamespace(name="GetObject"))
        request = Mock(url=f"{ENDPOINT}/{BUCKET}/validation/test")
        boundary.before_send(request)
        with self.assertRaises(B2Error):
            boundary.before_send(request)
        for url in (
            "https://attacker.invalid/" + BUCKET,
            ENDPOINT + "/other-bucket/key",
            "http://s3.us-east-005.backblazeb2.com/" + BUCKET,
        ):
            with self.assertRaises(B2Error):
                boundary.before_send(Mock(url=url))
        for operation in (
            "DeleteObject",
            "DeleteObjects",
            "PutBucketAcl",
            "CreateMultipartUpload",
        ):
            with self.assertRaises(B2Error):
                boundary.begin_call(SimpleNamespace(name=operation))
        # Actual SDK dispatch must hit the installed boundary before transport.
        with self.assertRaises(B2Error):
            self.client.delete_object(Bucket=BUCKET, Key="must-not-delete")
