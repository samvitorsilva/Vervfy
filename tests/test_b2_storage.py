"""Mock-only S3 tests plus real disposable PostgreSQL atomic admission tests."""

import concurrent.futures
import dataclasses
import hashlib
import io
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import sqlalchemy as sa
import test_staging_migrations as fixtures
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

import audio_store
from b2_routes import build_router, build_track_router
from b2_storage import (
    BUCKET,
    CACHE_CONTROL,
    MAX_PLAYBACK_RANGE_BYTES,
    STORAGE_CEILING,
    B2Error,
    B2StorageAdapter,
    B2TrackUnmapped,
    Object,
    PlaybackSigner,
    PostgresLedger,
    configured_adapter,
    parse_range,
)
from storage_providers import get_provider

DATA = b"synthetic-audio-content"


class MemoryLedger:
    """Test double only: concurrency and quotas are tested against PostgreSQL below."""

    def __init__(self):
        self.objects = {}
        self.charges = []
        self.charge_purposes = []
        self.track_objects = {}

    def reserve(self, owner, data, content_type="audio/mpeg"):
        obj = Object(
            uuid.uuid4(),
            owner,
            len(data),
            hashlib.sha256(data).hexdigest(),
            "held",
            None,
        )
        self.objects[obj.id] = obj
        return obj

    def reserve_track(self, owner, track_id, data, content_type="audio/mpeg"):
        obj = self.reserve(owner, data, content_type)
        if (owner, track_id) in self.track_objects:
            raise B2Error("Track already has retained audio")
        self.track_objects[(owner, track_id)] = obj.id
        return obj

    def ready(self, obj, version):
        self.objects[obj.id] = dataclasses.replace(obj, state="ready", version=version)

    def owned(self, owner, object_id):
        obj = self.objects.get(uuid.UUID(str(object_id)))
        if obj is None or obj.owner != owner or obj.state != "ready":
            raise B2Error("Object unavailable")
        return obj

    def inventory(self, owner=None):
        return {obj.key: obj for obj in self.objects.values()}

    def inventory_match(self, owner, object_id, size, version):
        obj = self.objects.get(uuid.UUID(str(object_id)))
        return bool(
            obj
            and obj.owner == owner
            and obj.size == size
            and (obj.version is None or obj.version == version)
        )

    def inventory_matches(self, owner, object_ids, sizes, versions):
        return len(object_ids) == len(sizes) == len(versions) and all(
            (obj := self.objects.get(object_id)) is not None
            and obj.size == size
            and (obj.version is None or obj.version == version)
            for object_id, size, version in zip(object_ids, sizes, versions)
        )

    def charge(self, owner, count, purpose="playback"):
        self.charges.append((owner, count))
        self.charge_purposes.append(purpose)

    def track_object(self, owner, track_id):
        object_id = self.track_objects.get((owner, track_id))
        if object_id is None:
            raise B2TrackUnmapped("Track audio unavailable")
        return self.owned(owner, object_id)


class B2MockTests(unittest.TestCase):
    def setUp(self):
        audio_store.set_supabase_storage_available(True)
        self.ledger = MemoryLedger()
        self.client = Mock()
        self.client.get_bucket_acl.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "Owner": {"ID": "private-owner"},
            "Grants": [
                {
                    "Grantee": {"Type": "CanonicalUser", "ID": "private-owner"},
                    "Permission": "FULL_CONTROL",
                }
            ],
        }
        self.client.list_object_versions.return_value = {
            "Versions": [],
            "IsTruncated": False,
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }
        self.client.put_object.return_value = {
            "VersionId": "v1",
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }
        self.client.get_object.side_effect = self.response
        self.adapter = B2StorageAdapter(
            self.ledger,
            self.client,
            PlaybackSigner(b"synthetic-signing-secret-32-bytes!"),
        )

    def tearDown(self):
        audio_store.set_supabase_storage_available(True)

    def response(self, **params):
        self.assertEqual(params["Bucket"], BUCKET)
        self.assertEqual(params["VersionId"], "v1")
        data, status, headers = DATA, 200, {}
        if "Range" in params:
            start, end = map(int, params["Range"][6:].split("-"))
            data, status = DATA[start : end + 1], 206
            headers["ContentRange"] = f"bytes {start}-{end}/{len(DATA)}"
        return {
            "Body": io.BytesIO(data),
            "VersionId": "v1",
            "ContentLength": len(data),
            "ResponseMetadata": {"HTTPStatusCode": status},
            **headers,
        }

    def uploaded(self):
        return self.adapter.upload("a", DATA)

    def test_recording_retry_verifies_existing_b2_version_without_second_put(self):
        from storage_lifecycle import RecordingReservation

        reservation = RecordingReservation(
            uuid.uuid4(),
            None,
            None,
            uuid.uuid4(),
            "b2",
            len(DATA),
            hashlib.sha256(DATA).hexdigest(),
            "audio/mpeg",
        )
        key = f"media/{reservation.object_id}"
        absent = {"Versions": [], "DeleteMarkers": [], "IsTruncated": False}
        present = {
            "Versions": [{"Key": key, "Size": len(DATA), "VersionId": "v1"}],
            "DeleteMarkers": [],
            "IsTruncated": False,
        }
        self.client.list_object_versions.side_effect = [absent, present]
        self.client.put_object.side_effect = TimeoutError("ambiguous response")

        with self.assertRaisesRegex(B2Error, "allocation retained"):
            self.adapter.upload_recording("a", reservation, DATA)
        self.assertEqual(self.client.put_object.call_count, 1)

        self.client.list_object_versions.return_value = present
        object_id = self.adapter.upload_recording("a", reservation, DATA)
        self.assertEqual(object_id, reservation.object_id)
        self.assertEqual(self.client.put_object.call_count, 1)
        self.assertEqual(self.ledger.owned("a", object_id).state, "ready")

    def test_b2_recording_retry_rejects_mismatched_provider_objects(self):
        from storage_lifecycle import RecordingReservation

        reservation = RecordingReservation(
            uuid.uuid4(),
            None,
            None,
            uuid.uuid4(),
            "b2",
            len(DATA),
            hashlib.sha256(DATA).hexdigest(),
            "audio/mpeg",
        )
        self.client.list_object_versions.return_value = {
            "Versions": [{
                "Key": f"media/{reservation.object_id}",
                "Size": len(DATA) + 1,
                "VersionId": "v1",
            }],
            "DeleteMarkers": [],
            "IsTruncated": False,
        }

        with self.assertRaises(B2Error):
            self.adapter.upload_recording("a", reservation, DATA)
        self.client.put_object.assert_not_called()

    def lease(self, object_id, owner="a", purpose="playback"):
        url = self.adapter.playback_url(owner, object_id, purpose)
        self.assertTrue(url.startswith("/api/b2/objects/"))
        values = {key: items[0] for key, items in parse_qs(urlsplit(url).query).items()}
        values["expires"] = int(values["expires"])
        return values

    def test_default_and_environment_cannot_enable_b2_or_delete(self):
        with patch.dict(
            "os.environ", {"VERVFY_B2_ENABLED": "1", "VERVFY_STORAGE_PROVIDER": "b2"}
        ):
            self.assertEqual(get_provider().provider_id, "supabase")
            with self.assertRaises(B2Error):
                configured_adapter()
            with self.assertRaises(audio_store.StorageError):
                get_provider("b2")
        self.assertFalse(hasattr(self.adapter, "delete"))
        self.assertFalse(hasattr(self.adapter, "delete_if_present"))

    def test_upload_is_one_put_private_no_store_and_exact_version_verified(self):
        object_id = self.uploaded()
        self.assertEqual(self.ledger.owned("a", object_id).version, "v1")
        self.assertEqual(self.client.put_object.call_count, 1)
        args = self.client.put_object.call_args.kwargs
        self.assertEqual(args["CacheControl"], CACHE_CONTROL)
        self.assertNotIn("ACL", args)
        self.assertEqual(args["Key"], f"media/{object_id}")
        self.client.list_object_versions.assert_called_once_with(
            Bucket=BUCKET, Prefix="media/", MaxKeys=1000
        )
        self.assertEqual(self.ledger.charges, [("a", len(DATA))])

    def test_b2_upload_keeps_its_private_and_quota_checks_when_supabase_is_degraded(self):
        audio_store.set_supabase_storage_available(False)
        object_id = self.uploaded()

        self.assertEqual(self.ledger.owned("a", object_id).version, "v1")
        self.client.get_bucket_acl.assert_called_once_with(Bucket=BUCKET)
        self.client.list_object_versions.assert_called_once()
        self.assertEqual(self.ledger.charges, [("a", len(DATA))])

    def test_failed_and_unknown_uploads_never_refund_or_retry(self):
        for response in (
            {"VersionId": "null"},
            {"VersionId": "v1", "ResponseMetadata": {"HTTPStatusCode": 500}},
        ):
            self.client.put_object.return_value = response
            with self.assertRaises(B2Error):
                self.uploaded()
        self.client.put_object.side_effect = TimeoutError("secret must not escape")
        with self.assertRaisesRegex(B2Error, "allocation retained") as result:
            self.uploaded()
        self.assertNotIn("secret", str(result.exception))
        self.assertEqual(self.client.put_object.call_count, 3)
        self.assertEqual(len(self.ledger.objects), 3)
        self.assertTrue(all(o.state == "held" for o in self.ledger.objects.values()))
        self.client.delete_object.assert_not_called()

    def test_upload_error_with_null_provider_response_retains_allocation(self):
        error = RuntimeError("private provider detail")
        error.response = None
        self.client.put_object.side_effect = error
        with self.assertRaisesRegex(B2Error, "allocation retained") as result:
            self.uploaded()
        self.assertNotIn("private provider detail", str(result.exception))
        self.assertEqual(self.client.put_object.call_count, 1)
        self.assertEqual(len(self.ledger.objects), 1)
        self.assertTrue(all(o.state == "held" for o in self.ledger.objects.values()))
        self.client.delete_object.assert_not_called()

    def test_public_acl_and_unaccounted_versions_block_put(self):
        self.client.get_bucket_acl.return_value["Grants"].append(
            {"Grantee": {"Type": "Group", "URI": "all-users"}}
        )
        with self.assertRaises(B2Error):
            self.uploaded()
        self.client.put_object.assert_not_called()

        self.setUp()
        for inventory in (
            {"IsTruncated": True},
            {"DeleteMarkers": [{}]},
            {"Versions": [{"Key": "existing", "VersionId": "old", "Size": 10}]},
        ):
            self.client.list_object_versions.return_value = {
                "ResponseMetadata": {"HTTPStatusCode": 200},
                "IsTruncated": False,
                **inventory,
            }
            with self.assertRaises(B2Error):
                self.uploaded()
        self.client.put_object.assert_not_called()

    def test_inventory_ignores_zero_byte_b2_folder_markers(self):
        self.client.list_object_versions.return_value["Versions"] = [
            {"Key": "media/.bzEmpty", "VersionId": "folder-v1", "Size": 0},
            {"Key": "media/nested/.bzEmpty", "VersionId": "nested-v1", "Size": 0},
        ]

        self.adapter._inventory("a")

        self.client.list_object_versions.return_value["Versions"].append(
            {"Key": "media/not-a-marker", "VersionId": "bad-v1", "Size": 0}
        )
        with self.assertRaises(B2Error):
            self.adapter._inventory("a")

    def test_inventory_accepts_other_accounts_without_loosening_object_access(self):
        obj = self.ledger.reserve("b", DATA)
        self.ledger.ready(obj, "account-b-version")
        obj = self.ledger.objects[obj.id]
        self.client.list_object_versions.return_value["Versions"] = [
            {"Key": obj.key, "VersionId": obj.version, "Size": obj.size}
        ]

        self.adapter._inventory("a")

        with self.assertRaises(B2Error):
            self.ledger.owned("a", obj.id)
        self.client.list_object_versions.return_value["Versions"][0]["Size"] += 1
        with self.assertRaises(B2Error):
            self.adapter._inventory("a")

    def test_account_upload_and_playback_with_shared_bucket_inventory(self):
        other_account = self.ledger.reserve("b", DATA)
        self.ledger.ready(other_account, "account-b-version")
        other_account = self.ledger.objects[other_account.id]
        self.client.list_object_versions.return_value["Versions"] = [
            {
                "Key": other_account.key,
                "VersionId": other_account.version,
                "Size": other_account.size,
            }
        ]

        uploaded_id = self.adapter.upload("a", DATA)
        self.assertEqual(self.ledger.owned("a", uploaded_id).version, "v1")

        with self.assertRaises(B2Error):
            self.adapter.playback_url("a", other_account.id)
        lease = self.lease(other_account.id, owner="b")
        self.client.get_object.side_effect = lambda **params: {
            "Body": io.BytesIO(DATA),
            "VersionId": params["VersionId"],
            "ContentLength": len(DATA),
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }
        self.assertEqual(
            self.adapter.content("b", other_account.id, **lease)[0], DATA
        )

    def test_range_replays_each_charge_and_offline_is_full_verified_download(self):
        object_id = self.uploaded()
        values = self.lease(object_id)
        for _ in range(2):
            data, status, headers = self.adapter.content(
                "a", object_id, **values, range_header="bytes=2-5"
            )
            self.assertEqual((data, status), (DATA[2:6], 206))
            self.assertEqual(headers["Content-Range"], f"bytes 2-5/{len(DATA)}")
        offline = self.lease(object_id, purpose="offline")
        self.assertEqual(self.adapter.content("a", object_id, **offline)[0], DATA)
        with self.assertRaises(B2Error):
            self.adapter.content("a", object_id, **offline, range_header="bytes=0-1")
        self.assertEqual(
            self.ledger.charges,
            [("a", len(DATA)), ("a", 4), ("a", len(DATA))],
        )
        self.assertEqual(
            self.ledger.charge_purposes,
            ["verification", "playback", "playback"],
        )
        self.assertEqual(self.client.get_object.call_count, 3)

    def test_playback_range_response_and_egress_reservation_are_capped(self):
        self.assertEqual(MAX_PLAYBACK_RANGE_BYTES, 4 * 1024 * 1024)
        data = b"x" * (MAX_PLAYBACK_RANGE_BYTES * 4)
        obj = self.ledger.reserve("a", data)
        self.ledger.ready(obj, "v1")
        values = self.lease(obj.id)

        def ranged_response(**params):
            start, end = map(int, params["Range"][6:].split("-"))
            body = data[start : end + 1]
            return {
                "Body": io.BytesIO(body),
                "VersionId": "v1",
                "ContentLength": len(body),
                "ContentRange": f"bytes {start}-{end}/{len(data)}",
                "ResponseMetadata": {"HTTPStatusCode": 206},
            }

        self.client.get_object.side_effect = ranged_response
        result, status, headers = self.adapter.content(
            "a", obj.id, **values, range_header="bytes=0-"
        )

        self.assertEqual(status, 206)
        self.assertEqual(len(result), MAX_PLAYBACK_RANGE_BYTES)
        self.assertEqual(
            headers["Content-Range"],
            f"bytes 0-{MAX_PLAYBACK_RANGE_BYTES - 1}/{len(data)}",
        )
        self.assertEqual(headers["Content-Length"], str(MAX_PLAYBACK_RANGE_BYTES))
        self.assertEqual(
            self.client.get_object.call_args.kwargs["Range"],
            f"bytes=0-{MAX_PLAYBACK_RANGE_BYTES - 1}",
        )
        self.assertEqual(self.ledger.charges, [("a", MAX_PLAYBACK_RANGE_BYTES)])

    def test_external_worker_admission_authorizes_without_direct_egress_charge(self):
        object_id = self.uploaded()
        values = self.lease(object_id)
        before_gets = self.client.get_object.call_count
        before_charges = list(self.ledger.charges)

        admission = self.adapter.authorize_external_content(
            "a", object_id, **values, range_header="bytes=2-5"
        )

        self.assertEqual(admission["object_id"], str(object_id))
        self.assertEqual(admission["version"], "v1")
        self.assertEqual(admission["size"], len(DATA))
        self.assertEqual(admission["digest"], hashlib.sha256(DATA).hexdigest())
        self.assertEqual(admission["content_type"], "audio/mpeg")
        self.assertEqual(admission["range"], [2, 5])
        self.assertEqual(admission["content_length"], 4)
        self.assertEqual(admission["status"], 206)
        self.assertEqual(self.ledger.charges, before_charges)
        self.assertEqual(self.client.get_object.call_count, before_gets)

    def test_external_worker_admission_rejects_wrong_owner_without_charge(self):
        object_id = self.uploaded()
        values = self.lease(object_id)
        before_charges = list(self.ledger.charges)
        before_gets = self.client.get_object.call_count

        with self.assertRaises(B2Error):
            self.adapter.authorize_external_content("another-account", object_id, **values)

        self.assertEqual(self.ledger.charges, before_charges)
        self.assertEqual(self.client.get_object.call_count, before_gets)

    def test_external_worker_admission_caps_ranges_before_fetch(self):
        data = b"x" * (MAX_PLAYBACK_RANGE_BYTES * 4)
        obj = self.ledger.reserve("a", data)
        self.ledger.ready(obj, "v1")
        values = self.lease(obj.id)

        admission = self.adapter.authorize_external_content(
            "a", obj.id, **values, range_header="bytes=0-"
        )

        self.assertEqual(admission["range"], [0, MAX_PLAYBACK_RANGE_BYTES - 1])
        self.assertEqual(admission["content_length"], MAX_PLAYBACK_RANGE_BYTES)
        self.assertEqual(self.ledger.charges, [])
        self.client.get_object.assert_not_called()

    def test_external_worker_admission_allows_complete_offline_object_only(self):
        object_id = self.uploaded()
        values = self.lease(object_id, purpose="offline")
        before_charges = list(self.ledger.charges)
        before_gets = self.client.get_object.call_count

        admission = self.adapter.authorize_external_content("a", object_id, **values)
        self.assertEqual(admission["range"], None)
        self.assertEqual(admission["status"], 200)
        self.assertEqual(admission["content_length"], len(DATA))

        with self.assertRaises(B2Error):
            self.adapter.authorize_external_content(
                "a", object_id, **values, range_header="bytes=0-2"
            )
        self.assertEqual(self.ledger.charges, before_charges)
        self.assertEqual(self.client.get_object.call_count, before_gets)

    def test_repeat_full_playback_uses_version_pinned_cache(self):
        object_id = self.uploaded()
        values = self.lease(object_id)
        before_gets = self.client.get_object.call_count
        before_charges = len(self.ledger.charges)
        first = self.adapter.content("a", object_id, **values)[0]
        after_first_gets = self.client.get_object.call_count
        second = self.adapter.content("a", object_id, **values)[0]
        self.assertEqual((first, second), (DATA, DATA))
        self.assertEqual(after_first_gets, before_gets + 1)
        self.assertEqual(self.client.get_object.call_count, after_first_gets)
        self.assertEqual(len(self.ledger.charges), before_charges + 1)

    def test_track_audio_prefix_uses_a_bounded_verification_range(self):
        object_id = self.adapter.upload("a", DATA)
        self.ledger.track_objects[("a", "track")] = object_id

        self.assertEqual(self.adapter.track_audio_prefix("a", "track", 4), DATA[:4])
        self.assertEqual(self.client.get_object.call_args.kwargs["Range"], "bytes=0-3")
        self.assertEqual(self.ledger.charge_purposes[-1], "verification")

    def test_track_audio_prefix_rejects_unbounded_or_invalid_size(self):
        object_id = self.adapter.upload("a", DATA)
        self.ledger.track_objects[("a", "track")] = object_id

        for invalid in (0, -1, True, 1.5):
            with self.subTest(invalid=invalid), self.assertRaises(B2Error):
                self.adapter.track_audio_prefix("a", "track", invalid)

    def test_playback_cache_is_account_scoped(self):
        object_id = self.uploaded()
        obj_a = self.ledger.owned("a", object_id)
        data_b = b"tenant-b-audio"
        obj_b = dataclasses.replace(
            obj_a,
            owner="b",
            size=len(data_b),
            digest=hashlib.sha256(data_b).hexdigest(),
        )
        lease = self.lease(object_id)
        self.adapter.content("a", object_id, **lease)
        self.client.get_object.side_effect = lambda **params: {
            "Body": io.BytesIO(data_b),
            "VersionId": "v1",
            "ContentLength": len(data_b),
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }
        before_gets = self.client.get_object.call_count
        self.assertEqual(self.adapter._read(obj_b), data_b)
        self.assertEqual(self.client.get_object.call_count, before_gets + 1)
        self.assertEqual(self.ledger.charges[-1], ("b", len(data_b)))

    def test_logout_invalidates_owner_cache(self):
        object_id = self.uploaded()
        lease = self.lease(object_id)
        self.adapter.content("a", object_id, **lease)
        self.assertEqual(self.adapter._playback_cache_bytes, len(DATA))

        import server

        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/logout",
                "headers": [],
                "query_string": b"",
                "scheme": "http",
                "server": ("test", 80),
                "client": ("test", 1234),
                "app": app,
                "session": {"user_id": "a", "sid": "logout-session"},
            }
        )
        with (
            patch.object(server.auth, "verify_csrf"),
            patch.object(server.session_store, "revoke") as revoke,
        ):
            response = server.logout(request)
        self.assertEqual(response.status_code, 204)
        revoke.assert_called_once_with("logout-session")
        self.assertEqual(self.adapter._playback_cache_bytes, 0)

        before_gets = self.client.get_object.call_count
        self.assertEqual(self.adapter.content("a", object_id, **lease)[0], DATA)
        self.assertEqual(self.client.get_object.call_count, before_gets + 1)

    def test_signatures_bind_account_version_purpose_object_and_expiry(self):
        object_id = self.uploaded()
        values = self.lease(object_id)
        before = self.client.get_object.call_count
        with self.assertRaises(B2Error):
            self.adapter.content("b", object_id, **values)
        for override in (
            {"purpose": "offline"},
            {"signature": "0" * 64},
            {"signature": "é" * 64},
            {"expires": 0},
        ):
            with self.assertRaises(B2Error):
                self.adapter.content("a", object_id, **(values | override))
        with (
            patch("b2_storage.time.time", return_value=values["expires"]),
            self.assertRaises(B2Error),
        ):
            self.adapter.content("a", object_id, **values)
        self.assertEqual(self.client.get_object.call_count, before)
        self.ledger.objects[object_id] = dataclasses.replace(
            self.ledger.objects[object_id], version="v2"
        )
        with self.assertRaises(B2Error):
            self.adapter.content("a", object_id, **values)

    def test_playback_lease_lifetime_is_longer_but_offline_capability_stays_short(self):
        object_id = self.uploaded()
        playback = self.lease(object_id)
        offline = self.lease(object_id, purpose="offline")
        self.assertEqual(playback["expires"] - int(time.time()), 900)
        self.assertEqual(offline["expires"] - int(time.time()), 60)

        obj = self.ledger.owned("a", object_id)
        with patch("b2_storage.time.time", return_value=playback["expires"] - 1):
            self.adapter.signer.verify(
                "a", obj, playback["expires"], "playback", playback["signature"]
            )
        with patch("b2_storage.time.time", return_value=playback["expires"]):
            with self.assertRaises(B2Error):
                self.adapter.signer.verify(
                    "a", obj, playback["expires"], "playback", playback["signature"]
                )

    def test_playback_lease_lifetime_is_longer_but_offline_capability_stays_short(self):
        object_id = self.uploaded()
        playback = self.lease(object_id)
        offline = self.lease(object_id, purpose="offline")
        self.assertEqual(playback["expires"] - int(time.time()), 900)
        self.assertEqual(offline["expires"] - int(time.time()), 60)

        obj = self.ledger.owned("a", object_id)
        with patch("b2_storage.time.time", return_value=playback["expires"] - 1):
            self.adapter.signer.verify(
                "a", obj, playback["expires"], "playback", playback["signature"]
            )
        with patch("b2_storage.time.time", return_value=playback["expires"]):
            with self.assertRaises(B2Error):
                self.adapter.signer.verify(
                    "a", obj, playback["expires"], "playback", playback["signature"]
                )

    def test_track_linked_lease_uses_existing_player_route_and_tenant_owner(self):
        object_id = self.adapter.upload_for_track("a", "track-a", DATA)
        app = FastAPI()

        @app.middleware("http")
        async def inject_test_session(request: Request, call_next):
            request.scope["session"] = {"sid": "track-session"}
            return await call_next(request)

        def require_user(request: Request):
            return {"id": "a"}

        app.include_router(build_track_router(self.adapter, require_user))
        with TestClient(app) as client:
            response = client.get("/api/tracks/track-a/playback-lease")
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["provider"], "b2")
            self.assertEqual(payload["expiresAt"] - payload["serverTime"], 900)
            self.assertIn(f"/api/b2/objects/{object_id}/content?", payload["url"])
            self.assertEqual(
                client.get("/api/tracks/track-b/playback-lease").status_code, 404
            )

    def test_ignored_range_wrong_version_checksum_truncation_and_oversize_fail_closed(
        self,
    ):
        object_id = self.uploaded()
        values = self.lease(object_id)
        for changes in (
            {"VersionId": "wrong"},
            {"ContentLength": 0},
            {"ContentRange": "bytes 0-1/99"},
            {"ResponseMetadata": {"HTTPStatusCode": 200}},
        ):
            response = self.response(Bucket=BUCKET, VersionId="v1", Range="bytes=0-1")
            body = response["Body"]
            response.update(changes)
            self.client.get_object.side_effect = None
            self.client.get_object.return_value = response
            with self.assertRaises(B2Error):
                self.adapter.content("a", object_id, **values, range_header="bytes=0-1")
            self.assertTrue(body.closed)
        for data in (DATA[:-1], DATA + b"extra", b"X" * len(DATA)):
            body = io.BytesIO(data)
            self.client.get_object.return_value = {
                "VersionId": "v1",
                "ContentLength": len(DATA),
                "Body": body,
                "ResponseMetadata": {"HTTPStatusCode": 200},
            }
            with self.assertRaises(B2Error):
                self.adapter.content("a", object_id, **values)
            self.assertTrue(body.closed)

    def test_bandwidth_denial_and_network_failure_are_charged_without_refund(self):
        object_id = self.uploaded()
        values = self.lease(object_id)
        self.client.get_object.side_effect = TimeoutError("credential")
        with self.assertRaises(B2Error):
            self.adapter.content("a", object_id, **values)
        self.assertEqual(len(self.ledger.charges), 2)
        self.ledger.charge = Mock(side_effect=B2Error("quota"))
        before = self.client.get_object.call_count
        with self.assertRaises(B2Error):
            self.adapter.content("a", object_id, **values)
        self.assertEqual(self.client.get_object.call_count, before)

    def test_range_parser(self):
        for header, expected in [
            ("bytes=2-", (2, 9)),
            ("bytes=-3", (7, 9)),
            ("bytes=0-999", (0, 9)),
        ]:
            self.assertEqual(parse_range(header, 10), expected)
        for header in (
            "bytes=0-1,3-4",
            "bytes=-0",
            "bytes=10-",
            "bytes=5-2",
            "bytes=-",
            "garbage",
        ):
            with self.assertRaises(B2Error):
                parse_range(header, 10)
        self.assertEqual(parse_range("bytes=2-", 10, max_length=3), (2, 4))
        self.assertEqual(parse_range("bytes=0-9", 10, max_length=3), (0, 2))
        self.assertEqual(parse_range("bytes=-5", 10, max_length=3), (7, 9))

    def test_http_requires_current_session_even_for_previously_signed_url(self):
        object_id = self.uploaded()
        import server

        session = {"user_id": "a", "sv": 1, "sid": "first"}
        app = FastAPI()

        @app.middleware("http")
        async def inject_test_cookie(request: Request, call_next):
            request.scope["session"] = session.copy()
            return await call_next(request)

        app.include_router(build_router(self.adapter))
        with (
            patch.object(
                server.user_store,
                "get_by_id",
                side_effect=lambda uid: {"id": uid, "session_version": 1},
            ),
            patch.object(server.session_store, "is_valid", return_value=True) as valid,
            patch.dict(
                "os.environ",
                {"VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "a"},
            ),
            TestClient(app) as client,
        ):
            lease = client.get(f"/api/b2/objects/{object_id}/lease").json()
            self.assertIn(lease["expiresAt"] - lease["serverTime"], (900, 901))
            url = lease["url"]
            response = client.get(url, headers={"Range": "bytes=2-5"})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, DATA[2:6])
            session["user_id"] = "b"
            self.assertEqual(client.get(url).status_code, 404)
            session.update(user_id="a", sid="second")
            self.assertEqual(client.get(url).status_code, 403)
            session["sid"] = "first"
            valid.return_value = False
            self.assertEqual(client.get(url).status_code, 401)
            self.assertEqual(
                client.get(f"/api/b2/objects/{object_id}/lease").status_code, 401
            )


class B2PostgresTests(unittest.TestCase):
    migration_target = "0037_b2_track_runtime_api"
    account_snapshot = staticmethod(fixtures.StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        fixtures.StagingPostgresTests.setUpClass.__func__(cls)
        cls.private = sa.create_engine(cls.url.set(username="migration_owner"))
        cls.addClassCleanup(cls.private.dispose)
        cls.runtime = sa.create_engine(cls.url.set(username="app_runtime"))
        cls.addClassCleanup(cls.runtime.dispose)
        # Additive upgrade from the exact Phase 1 schema; snapshot every old row.
        with cls.engine.connect() as c:
            cls.before = cls.account_snapshot(c)
        from alembic.config import Config

        from alembic import command

        with patch.dict(
            "os.environ",
            {
                "DATABASE_URL": cls.migration_url,
                "MIGRATION_DATABASE_URL": cls.migration_url,
            },
        ):
            command.upgrade(
                Config(str(fixtures.ROOT / "alembic.ini")),
                "0056_managed_storage_cleanup_gate",
            )
        with cls.private.connect() as c:
            cls.policy_default_disabled = not c.exec_driver_sql(
                "SELECT enabled FROM vervfy_b2.policy WHERE id=1"
            ).scalar_one()

    def setUp(self):
        # Tests retain their synthetic reservations; no refund/reset path is used.
        # Runtime operations exercise only the scoped app_runtime capabilities.
        self.ledger = PostgresLedger(self.runtime)
        with self.private.begin() as c:
            c.exec_driver_sql("UPDATE vervfy_b2.policy SET enabled=true")

    def policy(self, **values):
        allowed = {
            "storage_limit",
            "tenant_limit",
            "daily_limit",
            "monthly_limit",
            "tenant_daily_limit",
            "tenant_monthly_limit",
            "enabled",
        }
        assert set(values) <= allowed
        with self.private.begin() as c:
            for key, value in values.items():
                c.execute(
                    sa.text(f"UPDATE vervfy_b2.policy SET {key}=:value"),
                    {"value": value},
                )

    def test_00_combined_quota_blocks_each_provider_after_the_other(self):
        for first_b2 in (False, True):
            with self.engine.connect() as c:
                c.execute(
                    sa.text(
                        "INSERT INTO vervfy_storage.namespaces VALUES (1,:id,'disposable-test','https://vervfy.invalid','synthetic',false)"
                    ),
                    {"id": uuid.uuid4()},
                )
                c.exec_driver_sql(
                    "UPDATE vervfy_storage.quota_policy SET total_limit_bytes=10"
                )
                c.exec_driver_sql("SELECT set_config('app.current_user_id','a',true)")
                b2 = sa.text(
                    "INSERT INTO vervfy_b2.objects VALUES (:id,'a',6,repeat('0',64),'held',NULL,'audio/mpeg')"
                )
                supabase = sa.text(
                    "SELECT * FROM vervfy_storage.reserve_sized_object('audio','mp3',6,100)"
                )
                first, second = (b2, supabase) if first_b2 else (supabase, b2)
                c.execute(first, {"id": uuid.uuid4()})
                with self.assertRaises(DBAPIError) as error:
                    c.execute(second, {"id": uuid.uuid4()})
                self.assertEqual(error.exception.orig.sqlstate, "54000")

    def test_01_upgrade_preserves_accounts_and_runtime_uses_scoped_functions(self):
        with self.engine.connect() as c:
            self.assertEqual(self.account_snapshot(c), self.before)
            self.assertTrue(
                c.exec_driver_sql(
                    "SELECT has_schema_privilege('app_runtime','vervfy_b2','USAGE')"
                ).scalar_one()
            )
            for role in ("app_runtime", "storage_cleanup_worker", "google_auth_lookup"):
                for table in ("policy", "objects", "egress", "track_objects"):
                    self.assertFalse(
                        c.execute(
                            sa.text(
                                "SELECT has_table_privilege(:role,:table,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')"
                            ),
                            {"role": role, "table": "vervfy_b2." + table},
                        ).scalar_one()
                    )
            for signature in (
                "reserve_object(uuid,bigint,text,text)",
                "mark_object_ready(uuid,text)",
                "get_object(uuid)",
                "inventory_match(uuid,bigint,text)",
                "inventory_matches(uuid[],bigint[],text[])",
                "charge_egress(bigint,text)",
                "reserve_track_object(uuid,text,bigint,text,text)",
                "get_track_object(text)",
            ):
                self.assertTrue(
                    c.execute(
                        sa.text(
                            "SELECT has_function_privilege('app_runtime',:name,'EXECUTE')"
                        ),
                        {"name": "vervfy_b2." + signature},
                    ).scalar_one()
                )
            self.assertFalse(
                c.exec_driver_sql(
                    "SELECT has_function_privilege('app_runtime','vervfy_b2.guard_track_link()','EXECUTE')"
                ).scalar_one()
            )
            self.assertFalse(
                c.exec_driver_sql(
                    "SELECT has_function_privilege('app_runtime','vervfy_b2.require_enabled_actor()','EXECUTE')"
                ).scalar_one()
            )
            self.assertTrue(self.policy_default_disabled)
        self.policy(enabled=False)
        runtime = sa.create_engine(self.url.set(username="app_runtime"))
        try:
            with runtime.begin() as c:
                c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
                with self.assertRaises(DBAPIError):
                    c.execute(
                        sa.text(
                            "SELECT vervfy_b2.reserve_object(:id,1,:digest,'audio/mpeg')"
                        ),
                        {"id": uuid.uuid4(), "digest": "0" * 64},
                    )
        finally:
            runtime.dispose()
        self.policy(enabled=True)
        runtime = sa.create_engine(self.url.set(username="app_runtime"))
        try:
            with (
                self.assertRaisesRegex(RuntimeError, "roll back test allocation"),
                runtime.begin() as c,
            ):
                c.execute(sa.text("SELECT set_config('app.current_user_id','a',true)"))
                result = c.execute(
                    sa.text(
                        "SELECT vervfy_b2.reserve_object(:id,1,:digest,'audio/mpeg')"
                    ),
                    {"id": uuid.uuid4(), "digest": "1" * 64},
                ).scalar_one()
                self.assertIsNotNone(result)
                raise RuntimeError("roll back test allocation")
        finally:
            runtime.dispose()
        with self.private.begin() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT storage_limit FROM vervfy_b2.policy"
                ).scalar_one(),
                STORAGE_CEILING,
            )
            for table in ("policy", "objects", "egress"):
                self.assertEqual(
                    c.execute(
                        sa.text(
                            "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass(:table)"
                        ),
                        {"table": "vervfy_b2." + table},
                    ).scalar_one(),
                    True,
                )
            with self.assertRaises(DBAPIError), c.begin_nested():
                c.exec_driver_sql(
                    "UPDATE vervfy_b2.policy SET storage_limit=9000000001"
                )

    def test_02_retained_attempts_tenant_and_global_storage_and_bandwidth(self):
        self.policy(
            storage_limit=10,
            tenant_limit=6,
            daily_limit=10,
            monthly_limit=20,
            tenant_daily_limit=6,
            tenant_monthly_limit=12,
        )
        self.ledger.reserve("a", b"123456")
        with self.assertRaises(B2Error):
            self.ledger.reserve("a", b"x")
        self.ledger.reserve("b", b"1234")
        with self.assertRaises(B2Error):
            self.ledger.reserve("b", b"x")
        self.ledger.charge("a", 6, purpose="verification")
        with self.assertRaises(B2Error):
            self.ledger.charge("a", 1, purpose="verification")
        self.ledger.charge("b", 4, purpose="verification")
        with self.assertRaises(B2Error):
            self.ledger.charge("b", 1, purpose="verification")
        self.policy(daily_limit=100, monthly_limit=100)
        # With 6/10 retained bytes for a and 4/10 for b, b receives
        # 25% equal share + 20% storage share = 13.5 of the 30-byte pool.
        self.ledger.charge("b", 13, purpose="playback")
        with self.assertRaises(B2Error):
            self.ledger.charge("b", 1, purpose="playback")
        # Use the disposable cluster administrator so FORCE RLS does not hide
        # an empty track table from this trigger-only deletion check.
        with self.engine.begin() as c:
            c.exec_driver_sql(
                "INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id) "
                "SELECT owner,'retained-test',id FROM vervfy_b2.objects "
                "ORDER BY id LIMIT 1"
            )
            for table in ("objects", "egress", "track_objects"):
                for statement in (
                    f"DELETE FROM vervfy_b2.{table}",
                    f"TRUNCATE vervfy_b2.{table}",
                ):
                    with self.assertRaises(DBAPIError), c.begin_nested():
                        c.exec_driver_sql(statement)
        self.policy(
            storage_limit=STORAGE_CEILING,
            tenant_limit=157286400,
            daily_limit=250000000,
            monthly_limit=1000000000,
            tenant_daily_limit=100000000,
            tenant_monthly_limit=500000000,
        )

    def test_03_concurrent_accounts_cannot_oversubscribe(self):
        # Prior test retains ten bytes and twenty-three egress bytes.
        with self.private.connect() as c:
            storage = int(
                c.exec_driver_sql(
                    "SELECT coalesce(sum(size),0) FROM vervfy_b2.objects"
                ).scalar_one()
            )
            bandwidth = int(
                c.exec_driver_sql(
                    "SELECT coalesce(sum(bytes),0) FROM vervfy_b2.egress"
                ).scalar_one()
            )
        for kind in ("storage", "bandwidth"):
            admission = 8 if kind == "storage" else 5
            self.policy(storage_limit=storage + 8, daily_limit=bandwidth + admission)
            barrier = threading.Barrier(2)

            def admit(owner, barrier=barrier, kind=kind, admission=admission):
                barrier.wait(timeout=5)
                try:
                    if kind == "storage":
                        self.ledger.reserve(owner, b"12345678")
                    else:
                        self.ledger.charge(owner, admission)
                    return True
                except B2Error:
                    return False

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(admit, ("a", "b"))), [False, True])
        self.policy(storage_limit=STORAGE_CEILING, daily_limit=250000000)

    def test_04_version_and_identity_are_immutable(self):
        obj = self.ledger.reserve("a", DATA)
        with self.assertRaises(B2Error):
            self.ledger.owned("b", obj.id)
        self.ledger.ready(obj, "v1")
        self.assertEqual(self.ledger.owned("a", obj.id).version, "v1")
        with self.private.begin() as c:
            for change in (
                "owner='b'",
                "size=1",
                "version='v2'",
                "state='held',version=NULL",
            ):
                with self.assertRaises(DBAPIError), c.begin_nested():
                    c.execute(
                        sa.text(f"UPDATE vervfy_b2.objects SET {change} WHERE id=:id"),
                        {"id": obj.id},
                    )
        with self.assertRaises(B2Error):
            self.ledger.ready(obj, "v2")

    def test_04b_track_object_mapping_is_owner_scoped_and_append_only(self):
        obj = self.ledger.reserve_track("a", "embedded", DATA)
        self.ledger.ready(obj, "track-v1")
        self.assertTrue(self.ledger.inventory_match("a", obj.id, obj.size, "track-v1"))
        self.assertFalse(self.ledger.inventory_match("b", obj.id, obj.size, "track-v1"))
        linked = self.ledger.track_object("a", "embedded")
        self.assertEqual(
            (linked.id, linked.owner, linked.version), (obj.id, "a", "track-v1")
        )
        with self.assertRaises(B2Error):
            self.ledger.track_object("b", "embedded")
        with self.assertRaises(B2Error):
            self.ledger.reserve_track("b", "embedded", DATA)
        with self.assertRaises(DBAPIError), self.engine.begin() as c:
            c.execute(
                sa.text(
                    "DELETE FROM vervfy_b2.track_objects WHERE owner='a' AND track_id='embedded'"
                )
            )

    def test_04a_inventory_reconciliation_is_account_scoped(self):
        obj = self.ledger.reserve("a", DATA)
        self.ledger.ready(obj, "inventory-v1")
        self.assertTrue(self.ledger.inventory_match("a", obj.id, obj.size, "inventory-v1"))
        self.assertFalse(self.ledger.inventory_match("b", obj.id, obj.size, "inventory-v1"))

    def test_04c_shared_inventory_validation_preserves_object_isolation(self):
        account_a = self.ledger.reserve("a", DATA)
        account_b = self.ledger.reserve("b", DATA)
        self.ledger.ready(account_a, "account-a-version")
        self.ledger.ready(account_b, "account-b-version")

        self.assertTrue(
            self.ledger.inventory_matches(
                "a",
                [account_a.id, account_b.id],
                [account_a.size, account_b.size],
                ["account-a-version", "account-b-version"],
            )
        )
        self.assertFalse(
            self.ledger.inventory_matches(
                "a",
                [account_b.id],
                [account_b.size + 1],
                ["account-b-version"],
            )
        )
        self.assertFalse(
            self.ledger.inventory_match(
                "a", account_b.id, account_b.size, "account-b-version"
            )
        )
        with self.assertRaises(B2Error):
            self.ledger.owned("a", account_b.id)

    def test_04d_postgres_shared_inventory_function_validates_arrays_and_isolation(self):
        account_a = self.ledger.reserve("a", DATA)
        account_b = self.ledger.reserve("b", b"account-b-audio")
        self.ledger.ready(account_a, "account-a-version")
        self.ledger.ready(account_b, "account-b-version")

        ids = [account_a.id, account_b.id]
        sizes = [account_a.size, account_b.size]
        versions = ["account-a-version", "account-b-version"]

        # The real SECURITY DEFINER function must accept one shared bucket
        # inventory containing objects owned by different accounts.
        self.assertTrue(self.ledger.inventory_matches("a", ids, sizes, versions))

        # Shared inventory validation must not grant cross-account object access.
        self.assertFalse(
            self.ledger.inventory_match(
                "a", account_b.id, account_b.size, "account-b-version"
            )
        )
        with self.assertRaises(B2Error):
            self.ledger.owned("a", account_b.id)

        self.assertFalse(
            self.ledger.inventory_matches(
                "a", ids, [sizes[0], sizes[1] + 1], versions
            )
        )
        self.assertFalse(
            self.ledger.inventory_matches(
                "a", ids, sizes, ["account-a-version", "wrong-version"]
            )
        )

        # Exercise malformed inputs against PostgreSQL itself, not MemoryLedger.
        invalid_inputs = (
            (ids, sizes[:1], versions),
            ([account_a.id, account_a.id], [account_a.size] * 2,
             ["account-a-version"] * 2),
            ([account_a.id, None], [account_a.size, 1],
             ["account-a-version", "other-version"]),
            ([account_a.id], [0], ["account-a-version"]),
            ([account_a.id], [account_a.size], ["null"]),
            (None, sizes, versions),
            (ids, None, versions),
            (ids, sizes, None),
            ([uuid.uuid4() for _ in range(1001)], [1] * 1001,
             ["v"] * 1001),
        )
        for bad_ids, bad_sizes, bad_versions in invalid_inputs:
            with (
                self.subTest(
                    ids_length=None if bad_ids is None else len(bad_ids),
                    sizes_length=None if bad_sizes is None else len(bad_sizes),
                    versions_length=None if bad_versions is None else len(bad_versions),
                ),
                self.runtime.begin() as c,
            ):
                c.execute(
                    sa.text("SELECT set_config('app.current_user_id','a',true)")
                )
                result = c.execute(
                    sa.text("""
                            SELECT vervfy_b2.inventory_matches(
                                CAST(:ids AS uuid[]),
                                CAST(:sizes AS bigint[]),
                                CAST(:versions AS text[])
                            )
                        """),
                    {
                        "ids": bad_ids,
                        "sizes": bad_sizes,
                        "versions": bad_versions,
                    },
                ).scalar_one()
                self.assertFalse(result)

    def test_05_invalid_accounts_and_isolation_fail_closed(self):
        for owner in ("missing", "bad/owner", ""):
            with self.assertRaises(B2Error):
                self.ledger.reserve(owner, DATA)
        strict = self.private.execution_options(isolation_level="REPEATABLE READ")
        with self.assertRaises(B2Error):
            PostgresLedger(strict).reserve("a", DATA)

    def test_06_exact_decimal_nine_gb_boundary(self):
        # Synthetic metadata only: no large buffers and no provider requests.
        with self.private.begin() as c:
            used = int(
                c.exec_driver_sql(
                    "SELECT coalesce(sum(size),0) FROM vervfy_b2.objects"
                ).scalar_one()
            )
            remaining = STORAGE_CEILING - used - 1
            rows = []
            while remaining:
                size = min(remaining, 64 * 1024 * 1024)
                rows.append({"id": uuid.uuid4(), "size": size})
                remaining -= size
            c.execute(
                sa.text("""INSERT INTO vervfy_b2.objects
                VALUES (:id,cast(:id as text),:size,repeat('0',64),'held',NULL,'audio/mpeg')"""),
                rows,
            )
        self.ledger.reserve("a", b"x")
        with self.assertRaises(B2Error):
            self.ledger.reserve("b", b"x")
        with self.private.connect() as c:
            self.assertEqual(
                c.exec_driver_sql(
                    "SELECT coalesce(sum(size),0) FROM vervfy_b2.objects"
                ).scalar_one(),
                STORAGE_CEILING,
            )

    def test_07_monthly_limits_apply_independently_of_daily_limits(self):
        self.ledger.charge("a", 1, purpose="verification")
        self.ledger.charge("b", 1, purpose="verification")
        with self.private.connect() as c:
            total, tenant = (
                c.exec_driver_sql("""SELECT sum(bytes),sum(bytes) FILTER(WHERE owner='a')
                FROM vervfy_b2.egress""").one()
            )
        self.policy(tenant_monthly_limit=int(tenant))
        with self.assertRaises(B2Error):
            self.ledger.charge("a", 1, purpose="verification")
        self.policy(tenant_monthly_limit=500000000, monthly_limit=int(total))
        with self.assertRaises(B2Error):
            self.ledger.charge("b", 1, purpose="verification")
        self.policy(monthly_limit=1000000000)
        self.policy(daily_limit=250000000, monthly_limit=1000000000)
class ArtworkPublicationPostgresTests(unittest.TestCase):
    migration_target = B2PostgresTests.migration_target
    account_snapshot = staticmethod(B2PostgresTests.account_snapshot)
    setUpClass = classmethod(B2PostgresTests.setUpClass.__func__)
    setUp = B2PostgresTests.setUp

    def test_b2_artwork_sidecar_preserves_supabase_cover_references(self):
        owner, track = "a", "embedded"
        cover_data = b"supabase-inline-cover-reference"
        cover_path = None
        cover_url = "https://storage.example.invalid/original-cover"
        with self.engine.begin() as c:
            c.execute(sa.text("""
                INSERT INTO vervfy_storage.namespaces
                VALUES (1,:id,'disposable-test','https://vervfy.invalid','synthetic',false)
            """), {"id": uuid.uuid4()})
            c.execute(sa.text("SELECT set_config('app.current_user_id',:owner,true)"),
                      {"owner": owner})
            c.execute(sa.text("""
                UPDATE tracks SET cover_source='embedded', has_cover=true,
                    cover_data=:data, cover_path=:path, cover_url=:url
                WHERE user_id=:owner AND id=:track
            """), {"data": cover_data, "path": cover_path, "url": cover_url,
                   "owner": owner, "track": track})
        with self.engine.connect() as c:
            version = c.exec_driver_sql(
                "SELECT media_version FROM tracks WHERE user_id='a' AND id='embedded'"
            ).scalar_one()
        obj = self.ledger.reserve_track_artwork(owner, track, b"verified-sidecar")
        self.assertTrue(self.ledger.publish_artwork_copy(
            obj, "verified-sidecar-v", track, version
        ))
        with self.engine.connect() as c:
            fields = c.execute(sa.text("""
                SELECT cover_source,has_cover,cover_data,cover_path,cover_url
                FROM tracks WHERE user_id=:owner AND id=:track
            """), {"owner": owner, "track": track}).one()
        self.assertEqual(fields, ("embedded", True, cover_data, cover_path, cover_url))
        self.assertEqual(self.ledger.track_artwork(owner, track).id, obj.id)

    def test_concurrent_cover_publication_keeps_selected_cover_and_charges(self):
        owner, track = "a", "placeholder"
        with self.engine.connect() as c:
            version = c.exec_driver_sql(
                "SELECT media_version FROM tracks WHERE user_id='a' AND id='placeholder'"
            ).scalar_one()
        prepared = threading.Event()
        selected = threading.Event()

        def recover():
            obj = self.ledger.reserve_track_artwork(owner, track, b"embedded")
            self.ledger.charge(owner, obj.size)
            prepared.set()
            self.assertTrue(selected.wait(5))
            return obj, self.ledger.publish_artwork(obj, "embedded-v", track, version, "embedded")

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            recovery = pool.submit(recover)
            self.assertTrue(prepared.wait(5))
            try:
                user_art = self.ledger.reserve_track_artwork(owner, track, b"selected")
                self.assertTrue(self.ledger.publish_artwork(user_art, "user-v", track, version, "user"))
            finally:
                selected.set()
            stale, published = recovery.result(timeout=5)
        self.assertFalse(published)
        self.assertEqual(self.ledger.track_artwork(owner, track).id, user_art.id)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(sa.text(
                "SELECT state,size FROM vervfy_b2.objects WHERE id=:id"
            ), {"id": stale.id}).one(), ("held", stale.size))
            self.assertEqual(c.exec_driver_sql(
                "SELECT cover_source FROM tracks WHERE user_id='a' AND id='placeholder'"
            ).scalar_one(), "user")

    def test_superseded_mapping_rolls_back_ready_and_metadata(self):
        from b2_storage import B2ArtworkConflict
        owner, track = "a", "unknown"
        with self.engine.connect() as c:
            version = c.exec_driver_sql(
                "SELECT media_version FROM tracks WHERE user_id='a' AND id='unknown'"
            ).scalar_one()
        obj = self.ledger.reserve_track_artwork(owner, track, b"superseded")
        self.ledger.reset_track_artwork(owner, track)
        with self.assertRaises(B2ArtworkConflict):
            self.ledger.publish_artwork(obj, "verified", track, version, "embedded")
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql(
                "SELECT media_version FROM tracks WHERE user_id='a' AND id='unknown'"
            ).scalar_one(), version)
            self.assertEqual(c.execute(sa.text(
                "SELECT state FROM vervfy_b2.objects WHERE id=:id"
            ), {"id": obj.id}).scalar_one(), "held")
