"""Mock-only tests for the narrow Native B2 transport."""
import base64
import hashlib
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx

from b2_native import NativeB2Transport
from b2_storage import B2Error

BUCKET_ID = "0123456789abcdef01234567"
KEY_ID = "synthetickeyid"
KEY = "synthetic-application-key"
DATA = b"small synthetic audio"


class NativeTransportTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.upload_result = {
            "bucketId": BUCKET_ID,
            "fileName": "media/12345678-1234-1234-1234-123456789abc",
            "fileId": "4_zsynthetic_file_id",
            "contentLength": len(DATA),
            "contentSha1": hashlib.sha1(DATA).hexdigest(),
        }

        def handler(request):
            self.calls.append(request)
            path = urlsplit(str(request.url)).path
            if path.endswith("b2_authorize_account"):
                expected = "Basic " + base64.b64encode(
                    f"{KEY_ID}:{KEY}".encode()
                ).decode()
                if request.headers.get("Authorization") != expected:
                    return httpx.Response(401)
                return httpx.Response(200, json={
                    "apiInfo": {"storageApi": {
                        "apiUrl": "https://api001.backblazeb2.com",
                        "downloadUrl": "https://f001.backblazeb2.com",
                        "authorizationToken": "account-token-secret",
                        "allowed": {
                            "capabilities": [
                                "listBuckets", "listFiles", "readFiles", "writeFiles",
                                "deleteFiles",
                            ],
                            "buckets": [{"id": BUCKET_ID, "name": "vervfy-aiudio"}],
                            "namePrefix": "media/",
                        },
                    }}
                })
            if path.endswith("b2_list_buckets"):
                if request.method != "POST" or json.loads(request.content).get("bucketId") != BUCKET_ID:
                    return httpx.Response(400)
                return httpx.Response(200, json={"buckets": [{
                    "bucketId": BUCKET_ID,
                    "bucketName": "vervfy-aiudio",
                    "bucketType": "allPrivate",
                }]})
            if path.endswith("b2_get_upload_url"):
                if request.method != "POST" or json.loads(request.content).get("bucketId") != BUCKET_ID:
                    return httpx.Response(400)
                return httpx.Response(200, json={
                    "bucketId": BUCKET_ID,
                    "uploadUrl": "https://pod-000-1005-03.backblaze.com/b2api/v4/b2_upload_file",
                    "authorizationToken": "upload-token-secret",
                })
            if path.endswith("b2_upload_file"):
                if request.headers.get("Authorization") != "upload-token-secret":
                    return httpx.Response(401)
                self.upload_headers = dict(request.headers)
                self.upload_body = request.content
                return httpx.Response(200, json=self.upload_result)
            if path.endswith("b2_list_file_versions"):
                if request.method != "POST":
                    return httpx.Response(400)
                return httpx.Response(200, json={"files": []})
            if path.endswith("b2_download_file_by_id"):
                return httpx.Response(200, content=DATA, headers={
                    "Content-Length": str(len(DATA)),
                    "X-Bz-File-Id": "4_zsynthetic_file_id",
                })
            return httpx.Response(404)

        self.client = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            trust_env=False,
        )
        self.transport = NativeB2Transport(
            KEY_ID, KEY, BUCKET_ID, client=self.client
        )

    def tearDown(self):
        self.client.close()

    def test_authorizes_with_explicit_key_and_checks_scope(self):
        request = self.calls[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(urlsplit(str(request.url)).path,
                         "/b2api/v4/b2_authorize_account")
        self.assertNotIn(KEY, str(request.url))
        self.assertTrue(self.transport.private_bucket())

    def test_upload_sends_provider_sha1_and_keeps_sha256_metadata(self):
        key = "media/12345678-1234-1234-1234-123456789abc"
        digest = hashlib.sha256(DATA).hexdigest()
        result = self.transport.put_object(
            key=key, data=DATA, content_type="audio/mpeg",
            cache_control="private, no-store", sha256=digest,
        )
        self.assertEqual(result["fileId"], "4_zsynthetic_file_id")
        self.assertEqual(self.upload_body, DATA)
        self.assertEqual(
            self.upload_headers["x-bz-content-sha1"],
            hashlib.sha1(DATA).hexdigest(),
        )
        self.assertEqual(self.upload_headers["x-bz-info-sha256"], digest)
        self.assertEqual(self.upload_headers["content-length"], str(len(DATA)))
        self.assertIsNone(self.transport._upload_url)
        self.assertIsNone(self.transport._upload_token)

    def test_upload_rejects_bad_provider_checksum_and_does_not_retry(self):
        self.upload_result["contentSha1"] = "0" * 40
        with self.assertRaises(B2Error):
            self.transport.put_object(
                key="media/12345678-1234-1234-1234-123456789abc",
                data=DATA, content_type="audio/mpeg",
                cache_control="private, no-store",
                sha256=hashlib.sha256(DATA).hexdigest(),
            )
        uploads = [r for r in self.calls if urlsplit(str(r.url)).path.endswith("b2_upload_file")]
        self.assertEqual(len(uploads), 1)

    def test_rejects_key_with_missing_capability_or_wrong_bucket(self):
        def invalid_auth(request):
            return httpx.Response(200, json={"apiInfo": {"storageApi": {
                "apiUrl": "https://api001.backblazeb2.com",
                "downloadUrl": "https://f001.backblazeb2.com",
                "authorizationToken": "token",
                "allowed": {
                    "capabilities": ["listBuckets", "listFiles", "readFiles"],
                    "buckets": [{"id": BUCKET_ID, "name": "vervfy-aiudio"}],
                    "namePrefix": "media/",
                },
            }}})
        client = httpx.Client(transport=httpx.MockTransport(invalid_auth))
        self.addCleanup(client.close)
        with self.assertRaises(B2Error):
            NativeB2Transport(KEY_ID, KEY, BUCKET_ID, client=client)

    def test_rejects_unrestricted_bucket_or_filename_prefix(self):
        invalid_scopes = (
            {"buckets": None, "namePrefix": "media/"},
            {"buckets": [], "namePrefix": "media/"},
            {"buckets": [{"id": "otherbucketid0123456789", "name": "vervfy-aiudio"}],
             "namePrefix": "media/"},
            {"buckets": [
                {"id": BUCKET_ID, "name": "vervfy-aiudio"},
                {"id": "otherbucketid0123456789", "name": "other"},
            ], "namePrefix": "media/"},
            {"buckets": [{"id": BUCKET_ID, "name": "vervfy-aiudio"}],
             "namePrefix": None},
            {"buckets": [{"id": BUCKET_ID, "name": "vervfy-aiudio"}],
             "namePrefix": ""},
            {"buckets": [{"id": BUCKET_ID, "name": "vervfy-aiudio"}],
             "namePrefix": "other/"},
        )
        for scope in invalid_scopes:
            with self.subTest(scope=scope):
                def invalid_scope(request):
                    return httpx.Response(200, json={"apiInfo": {"storageApi": {
                        "apiUrl": "https://api001.backblazeb2.com",
                        "downloadUrl": "https://f001.backblazeb2.com",
                        "authorizationToken": "token",
                        "allowed": {
                            "capabilities": [
                                "listBuckets", "listFiles", "readFiles", "writeFiles"
                            ],
                            **scope,
                        },
                    }}})
                client = httpx.Client(transport=httpx.MockTransport(invalid_scope))
                with self.assertRaises(B2Error):
                    NativeB2Transport(KEY_ID, KEY, BUCKET_ID, client=client)
                client.close()

    def test_accepts_api_v4_bucket_array_and_scoped_key_with_extra_capabilities(self):
        # Backblaze's dashboard "Read and Write" preset can include deleteFiles.
        # The adapter never exposes a delete operation; the extra permission remains
        # a key-compromise risk and is not represented as least privilege.
        self.assertTrue(self.transport.private_bucket())
        allowed = self.calls[0]
        self.assertEqual(
            urlsplit(str(allowed.url)).path,
            "/b2api/v4/b2_authorize_account",
        )

    def test_rejects_public_bucket_and_unapproved_hosts(self):
        self.transport._json = lambda *args, **kwargs: {"buckets": [{
            "bucketId": BUCKET_ID, "bucketName": "vervfy-aiudio",
            "bucketType": "allPublic",
        }]}
        with self.assertRaises(B2Error):
            self.transport.private_bucket()
        with self.assertRaises(B2Error):
            self.transport._request("GET", "https://attacker.invalid/api")

    def test_rejects_redirects(self):
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(302, headers={"Location": "https://attacker.invalid"})
            ),
            follow_redirects=False,
        )
        self.addCleanup(client.close)
        transport = object.__new__(NativeB2Transport)
        transport._client = client
        with self.assertRaises(B2Error):
            transport._request("GET", "https://api001.backblazeb2.com/test")


if __name__ == "__main__":
    unittest.main()
