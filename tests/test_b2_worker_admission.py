import time
import uuid
from unittest import TestCase

from b2_storage import B2Error, B2StorageAdapter, Object, PlaybackSigner


class RecordingLedger:
    def __init__(self, obj):
        self.obj = obj
        self.charges = []

    def owned(self, owner, object_id):
        if owner != self.obj.owner or str(object_id) != str(self.obj.id):
            raise B2Error("Object unavailable")
        return self.obj

    def charge(self, owner, count, purpose="playback"):
        self.charges.append((owner, count, purpose))


class ExternalPlaybackAdmissionTests(TestCase):
    def setUp(self):
        self.obj = Object(
            uuid.uuid4(), "account-one", 900_000, "a" * 64,
            "ready", "version-one", "audio/mpeg",
        )
        self.ledger = RecordingLedger(self.obj)
        self.adapter = object.__new__(B2StorageAdapter)
        self.adapter.ledger = self.ledger
        self.adapter.signer = PlaybackSigner(b"s" * 32)
        self.expires = int(time.time()) + 45
        self.signature = self.adapter.signer._mac(
            self.obj.owner, self.obj, self.expires, "playback"
        )

    def test_range_admission_does_not_consume_direct_egress_quota(self):
        result = self.adapter.authorize_external_content(
            self.obj.owner, str(self.obj.id), self.expires, "playback",
            self.signature, "bytes=100-199",
        )
        self.assertEqual(self.ledger.charges, [])
        self.assertEqual(result, {
            "object_id": str(self.obj.id),
            "version": "version-one",
            "size": 900_000,
            "digest": "a" * 64,
            "content_type": "audio/mpeg",
            "range": [100, 199],
            "content_length": 100,
            "status": 206,
        })

    def test_full_object_admission_does_not_consume_direct_egress_quota(self):
        result = self.adapter.authorize_external_content(
            self.obj.owner, str(self.obj.id), self.expires, "playback",
            self.signature, None,
        )
        self.assertEqual(self.ledger.charges, [])
        self.assertEqual(result["range"], None)
        self.assertEqual(result["status"], 200)

    def test_invalid_signature_never_charges(self):
        with self.assertRaises(B2Error):
            self.adapter.authorize_external_content(
                self.obj.owner, str(self.obj.id), self.expires, "playback",
                "0" * 64, "bytes=0-99",
            )
        self.assertEqual(self.ledger.charges, [])

    def test_offline_admission_requires_and_allows_complete_object_only(self):
        signature = self.adapter.signer._mac(
            self.obj.owner, self.obj, self.expires, "offline"
        )
        result = self.adapter.authorize_external_content(
            self.obj.owner, str(self.obj.id), self.expires, "offline", signature, None
        )
        self.assertEqual(result["range"], None)
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["content_length"], self.obj.size)
        with self.assertRaises(B2Error):
            self.adapter.authorize_external_content(
                self.obj.owner, str(self.obj.id), self.expires, "offline", signature,
                "bytes=0-99",
            )
        self.assertEqual(self.ledger.charges, [])
