"""Synthetic app-level B2 upload, player lease, seek and session checks."""

import asyncio
import hashlib
import io
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException, Request

import server
from b2_routes import artwork_account_enabled, build_router, build_track_router
from b2_storage import (
    B2Error,
    B2QuotaError,
    B2StorageAdapter,
    B2TrackUnmapped,
    B2UploadNotStarted,
    Object,
    PlaybackSigner,
    PostgresLedger,
    parse_range,
)
from request_limits import RequestSizeLimitMiddleware

DATA = b"synthetic-audio-content"


class SyntheticAdapter:
    def __init__(self):
        self.signer = PlaybackSigner(b"synthetic-signing-secret-32-bytes!")
        self.tracks = {}
        self.admissions = []

    def authorize_external_content(self, owner, object_id, expires, purpose, signature, range_header=None):
        obj = next((item for item in self.tracks.values() if str(item.id) == str(object_id)), None)
        if obj is None or obj.owner != owner:
            raise B2Error("Object unavailable")
        self.signer.verify(owner, obj, expires, purpose, signature)
        byte_range = parse_range(range_header, obj.size, max_length=1024 * 1024)
        length = obj.size if byte_range is None else byte_range[1] - byte_range[0] + 1
        self.admissions.append((owner, length, purpose))
        return {
            "object_id": str(obj.id),
            "version": obj.version,
            "size": obj.size,
            "digest": obj.digest,
            "content_type": obj.content_type,
            "range": list(byte_range) if byte_range is not None else None,
            "content_length": length,
            "status": 206 if byte_range is not None else 200,
        }

    def prepare_upload(self, owner):
        return None

    def upload_for_track(self, owner, track_id, data, content_type):
        if hashlib.sha256(data).hexdigest() != track_id:
            raise B2Error("Track content mismatch")
        if (owner, track_id) in self.tracks:
            raise B2Error("Track already has a B2 object")
        obj = Object(uuid.uuid4(), owner, len(data), hashlib.sha256(data).hexdigest(), "ready", "synthetic-v1", content_type)
        self.tracks[(owner, track_id)] = obj
        return obj.id

    def playback_url(self, owner, object_id, purpose="playback", ttl=60):
        obj = next((item for item in self.tracks.values() if str(item.id) == str(object_id)), None)
        if obj is None or obj.owner != owner:
            raise B2Error("Object unavailable")
        return self.signer.issue(owner, obj, purpose, ttl)

    def playback_url_for_track(self, owner, track_id, purpose="playback", ttl=60):
        obj = self.tracks.get((owner, track_id))
        if obj is None:
            raise B2TrackUnmapped("Track audio unavailable")
        return self.signer.issue(owner, obj, purpose, ttl)

    def content(self, owner, object_id, expires, purpose, signature, range_header=None):
        obj = next((item for item in self.tracks.values() if str(item.id) == str(object_id)), None)
        if obj is None or obj.owner != owner:
            raise B2Error("Object unavailable")
        self.signer.verify(owner, obj, expires, purpose, signature)
        byte_range = parse_range(range_header, obj.size)
        data = DATA if byte_range is None else DATA[byte_range[0] : byte_range[1] + 1]
        headers = {"Accept-Ranges": "bytes", "Content-Length": str(len(data))}
        if byte_range:
            headers["Content-Range"] = f"bytes {byte_range[0]}-{byte_range[1]}/{obj.size}"
        return data, 206 if byte_range else 200, headers


class SyntheticUploadFile:
    filename = "track.mp3"

    def __init__(self, data):
        self.data = data
        self.reads = 0

    async def read(self, _size):
        if self.reads:
            return b""
        self.reads += 1
        return self.data

    async def close(self):
        return None


class B2ApplicationIntegrationTests(unittest.TestCase):
    def setUp(self):
        server.audio_store.set_supabase_storage_available(True)
        self.adapter = SyntheticAdapter()

    def tearDown(self):
        server.audio_store.set_supabase_storage_available(True)

    def test_artwork_is_enabled_without_account_allowlist_or_separate_switch(self):
        with patch.dict(
            "os.environ",
            {"VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "account1"},
            clear=False,
        ):
            self.assertTrue(artwork_account_enabled("new-account"))
            self.assertTrue(artwork_account_enabled("account1", "1"))

    def test_artwork_upload_is_resized_and_encoded_as_webp(self):
        from PIL import Image

        source = io.BytesIO()
        Image.new("RGB", (2400, 1200), "red").save(source, "PNG")
        raw = source.getvalue()

        class ArtworkFile:
            filename = "cover.png"

            def __init__(self):
                self.sent = False

            async def read(self, _size):
                if self.sent:
                    return b""
                self.sent = True
                return raw

            async def close(self):
                return None

        class ArtworkAdapter:
            data = None

            def upload_artwork_for_track(self, owner, track_id, data, *, expected_version, source):
                self.data = data
                return uuid.uuid4()

        adapter = ArtworkAdapter()
        router = build_router(
            adapter=adapter,
            require_user=lambda: None,
            require_csrf=lambda: None,
            require_writes=lambda: None,
            library_factory=lambda _owner: SimpleNamespace(
                get=lambda _track: SimpleNamespace(media_version=uuid.uuid4()),
            ),
            b2_account_enabled=lambda _owner: True,
            b2_artwork_enabled=lambda _owner: True,
        )
        route = next(
            route
            for route in router.routes
            if route.path.endswith("/artwork") and route.methods == {"PUT"}
        )
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(b2_storage_adapter=adapter))
        )
        result = asyncio.run(
            route.endpoint(
                "track1", request, ArtworkFile(), {"id": "account1"}, None, None
            )
        )
        compressed = Image.open(io.BytesIO(adapter.data))
        self.assertEqual(result["content_type"], "image/webp")
        self.assertEqual(compressed.format, "WEBP")
        self.assertEqual(compressed.size, (2048, 1024))
        self.assertLess(len(adapter.data), len(raw))

    def test_existing_track_playback_lease_remains_available(self):
        import json
        from urllib.parse import parse_qs, urlsplit

        track_id = hashlib.sha256(DATA).hexdigest()
        object_id = self.adapter.upload_for_track("a", track_id, DATA, "audio/mpeg")
        router = build_track_router(self.adapter, require_user=lambda: None)
        route = next(route for route in router.routes if route.path.endswith("playback-lease"))
        request = self.request(FastAPI(), {"sid": "existing-playback-session"})

        response = route.endpoint(track_id, request, {"id": "a"})

        lease = json.loads(response.body)
        parsed = urlsplit(lease["url"])
        self.assertEqual(lease["provider"], "b2")
        self.assertIn(f"/api/b2/objects/{object_id}/content", parsed.path)
        self.assertEqual(len(parse_qs(parsed.query)["session"][0]), 64)

    @staticmethod
    def request(app, session=None):
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 1),
            "scheme": "http",
            "app": app,
            "session": session or {},
        }
        return Request(scope)

    def test_startup_builds_b2_adapter_only_from_explicit_single_account_secrets(self):
        import base64

        client = Mock()
        database_engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        signing_key = base64.urlsafe_b64encode(b"s" * 32).decode().rstrip("=")
        settings = {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "account-one",
            "VERVFY_B2_KEY_ID": "synthetickeyid1234567890",
            "VERVFY_B2_APPLICATION_KEY": "synthetic-application-key-value",
            "VERVFY_B2_PLAYBACK_SIGNING_KEY_B64": signing_key,
        }
        with (
            patch.object(server, "_require_migrated_schema"),
            patch.object(server, "is_production", False),
            patch.object(server.audio_store, "enabled", return_value=False),
            patch.object(server.user_store, "count", return_value=1),
            patch("database.engine", database_engine),
            patch("b2_s3.build_s3_transport", return_value=client) as build,
            patch.dict("os.environ", settings, clear=False),
        ):
            server.startup()

        adapter = server.app.state.b2_storage_adapter
        self.assertIsInstance(adapter, B2StorageAdapter)
        self.assertIs(adapter.ledger.engine, database_engine)
        self.assertIs(adapter.client, client)
        self.assertEqual(adapter.signer.secret, b"s" * 32)
        build.assert_called_once_with(
            settings["VERVFY_B2_KEY_ID"], settings["VERVFY_B2_APPLICATION_KEY"]
        )
        server.close_b2_adapter()
        client.close.assert_called_once()

    def test_supabase_402_degrades_without_blocking_independent_b2_setup(self):
        import base64

        adapter = object()
        signing_key = base64.urlsafe_b64encode(b"s" * 32).decode().rstrip("=")
        settings = {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "account-one",
            "VERVFY_B2_KEY_ID": "synthetickeyid1234567890",
            "VERVFY_B2_APPLICATION_KEY": "synthetic-application-key-value",
            "VERVFY_B2_PLAYBACK_SIGNING_KEY_B64": signing_key,
        }
        prior_adapter = server.app.state.b2_storage_adapter
        server.app.state.b2_storage_adapter = None
        try:
            with (
                patch.object(server, "_require_migrated_schema"),
                patch.object(server, "is_production", True),
                patch.object(server.audio_store, "enabled", return_value=True),
                patch.object(
                    server.audio_store,
                    "bucket_is_private",
                    side_effect=server.audio_store.SupabaseStoragePaymentRequired(
                        "Supabase Storage bucket verification returned HTTP 402"
                    ),
                ),
                patch.object(server.user_store, "count", return_value=1),
                patch.object(server, "configured_b2_adapter", return_value=adapter) as configure,
                patch.dict("os.environ", settings, clear=False),
            ):
                server.startup()

            self.assertEqual(server.app.state.supabase_storage_status, "degraded")
            with self.assertRaises(server.audio_store.SupabaseStorageUnavailable):
                server.audio_store.require_supabase_storage_available()
            self.assertIs(server.app.state.b2_storage_adapter, adapter)
            configure.assert_called_once_with()
        finally:
            server.app.state.b2_storage_adapter = prior_adapter

    def test_non_402_supabase_verification_errors_still_fail_startup(self):
        with (
            patch.object(server, "_require_migrated_schema"),
            patch.object(server, "is_production", False),
            patch.object(server.audio_store, "enabled", return_value=True),
            patch.object(
                server.audio_store,
                "bucket_is_private",
                side_effect=server.audio_store.StorageError(
                    "Supabase Storage verification failed"
                ),
            ),
            patch.object(server.user_store, "count") as count,
        ):
            with self.assertRaisesRegex(
                server.audio_store.StorageError,
                "Supabase Storage verification failed",
            ):
                server.startup()
        self.assertEqual(server.app.state.supabase_storage_status, "unverified")
        count.assert_not_called()

    def test_private_supabase_probe_restores_normal_storage_mode(self):
        server.audio_store.set_supabase_storage_available(False)
        with (
            patch.object(server, "_require_migrated_schema"),
            patch.object(server, "is_production", False),
            patch.object(server.audio_store, "enabled", return_value=True),
            patch.object(server.audio_store, "bucket_is_private", return_value=True),
            patch.object(server.user_store, "count", return_value=1),
            patch.dict("os.environ", {"VERVFY_B2_ENABLED": "0"}, clear=False),
        ):
            server.startup()

        self.assertEqual(server.app.state.supabase_storage_status, "verified")
        server.audio_store.require_supabase_storage_available()

    def test_startup_keeps_b2_absent_by_default_and_preserves_supabase(self):
        with (
            patch.object(server, "_require_migrated_schema"),
            patch.object(server, "is_production", False),
            patch.object(server.audio_store, "enabled", return_value=False),
            patch.object(server.user_store, "count", return_value=1),
            patch("b2_s3.build_s3_transport") as build,
            patch.dict("os.environ", {"VERVFY_B2_ENABLED": "0"}, clear=False),
        ):
            server.startup()

        self.assertIsNone(server.app.state.b2_storage_adapter)
        build.assert_not_called()

    def test_invalid_b2_startup_settings_disable_only_b2(self):
        with (
            patch.object(server, "_require_migrated_schema"),
            patch.object(server, "is_production", False),
            patch.object(server.audio_store, "enabled", return_value=False),
            patch.object(server.user_store, "count", return_value=1),
            patch("b2_s3.build_s3_transport") as build,
            patch.dict(
                "os.environ",
                {
                    "VERVFY_B2_ENABLED": "1",
                    "VERVFY_B2_ACCOUNT_ALLOWLIST": "account-one,account-two",
                },
                clear=False,
            ),
        ):
            server.startup()

        self.assertIsNone(server.app.state.b2_storage_adapter)
        build.assert_not_called()

    def test_http_surface_is_closed_without_explicit_adapter_injection(self):
        app = FastAPI()
        router = build_router(
            require_user=lambda: {"id": "a"},
            require_csrf=lambda: None,
            library_factory=lambda _owner: None,
        )
        route = next(route for route in router.routes if route.path.endswith("/{object_id}/lease"))
        with self.assertRaises(HTTPException) as result:
            route.endpoint(
                request=self.request(app),
                object_id="11111111-1111-4111-8111-111111111111",
                purpose="playback",
                user={"id": "a"},
            )
        self.assertEqual(result.exception.status_code, 404)

    def test_supabase_playback_remains_the_default_without_injected_capability(self):
        app = FastAPI()
        library = SimpleNamespace(
            audio_info=lambda _track: SimpleNamespace(storage_path="supabase/path")
        )
        with patch.object(server, "get_library", return_value=library), patch.object(
            server.audio_security, "enabled", return_value=True
        ), patch.object(
            server.audio_store,
            "create_audio_lease",
            return_value={"url": "/storage/v1/object/sign/test?token=synthetic"},
        ):
            response = server.track_playback_lease(
                "synthetic-track", self.request(app), {"id": "a"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"/storage/v1/object/sign/test", response.body)

    def test_b2_eligibility_is_global_and_ignores_legacy_allowlist(self):
        from b2_routes import account_enabled

        self.assertFalse(account_enabled("a", enabled="0", accounts="a"))
        self.assertTrue(account_enabled("new-account", enabled="1", accounts="ab"))
        self.assertTrue(account_enabled("a", enabled="1", accounts="b, a"))


    def test_offline_flag_and_supabase_fallback(self):
        track = hashlib.sha256(DATA).hexdigest()
        self.adapter.upload_for_track("a", track, DATA, "audio/mpeg")
        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter
        request = self.request(app, {"sid": "offline-session"})
        library = SimpleNamespace(
            audio_info=lambda _: SimpleNamespace(storage_path="supabase/path")
        )

        with patch.object(server, "get_library", return_value=library), patch.object(
            server.audio_security, "enabled", return_value=True
        ), patch.object(
            server.audio_store, "create_audio_lease", return_value={"url": "/supabase"}
        ) as fallback, patch.dict("os.environ", {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "a",
            "VERVFY_B2_OFFLINE_ENABLED": "0",
        }):
            with self.assertRaises(HTTPException) as denied:
                server.track_playback_lease(track, request, {"id": "a"}, purpose="offline")
            self.assertEqual(denied.exception.status_code, 404)
            fallback.assert_not_called()

            response = server.track_playback_lease(track, request, {"id": "a"})
            self.assertEqual(response.status_code, 200)

            fallback.reset_mock()
            with self.assertRaises(HTTPException) as unmapped_offline_denied:
                server.track_playback_lease(
                    "unmapped", request, {"id": "a"}, purpose="offline"
                )
            self.assertEqual(unmapped_offline_denied.exception.status_code, 404)
            fallback.assert_not_called()

            with self.assertRaises(HTTPException) as invalid_purpose:
                server.track_playback_lease(
                    track, request, {"id": "a"}, purpose="unexpected"
                )
            self.assertEqual(invalid_purpose.exception.status_code, 404)

            with patch.dict("os.environ", {"VERVFY_B2_OFFLINE_ENABLED": "1"}):
                response = server.track_playback_lease(
                    track, request, {"id": "a"}, purpose="offline"
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"purpose=offline", response.body)

            fallback.reset_mock()
            with patch.object(
                self.adapter, "playback_url_for_track", side_effect=B2Error("Unavailable")
            ):
                with self.assertRaises(HTTPException) as failed:
                    server.track_playback_lease(track, request, {"id": "a"})
                self.assertEqual(failed.exception.status_code, 503)
            fallback.assert_not_called()

    def test_account_without_allowlist_uses_b2_playback(self):
        track_id = hashlib.sha256(DATA).hexdigest()
        self.adapter.upload_for_track("a", track_id, DATA, "audio/mpeg")
        library = SimpleNamespace(audio_info=lambda _track: SimpleNamespace(storage_path="supabase/path"))
        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter
        with patch.object(server, "get_library", return_value=library), patch.object(
            server.audio_security, "enabled", return_value=True
        ), patch.object(server.audio_store, "create_audio_lease", return_value={"url": "/supabase"}), patch.dict(
            "os.environ", {"VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "someone-else"}
        ):
            response = server.track_playback_lease(track_id, self.request(app, {"sid": "sid"}), {"id": "a"})
        self.assertIn(b'"provider": "b2"', response.body)

    def test_b2_canary_routes_ready_held_supabase_only_and_b2_only_tracks(self):
        ready = hashlib.sha256(DATA).hexdigest()
        b2_only_data = b"b2-only-audio-content"
        b2_only = hashlib.sha256(b2_only_data).hexdigest()
        self.adapter.upload_for_track("a", ready, DATA, "audio/mpeg")
        self.adapter.upload_for_track("a", b2_only, b2_only_data, "audio/mpeg")
        paths = {ready: "supabase/ready", "held": "supabase/held", "supabase-only": "supabase/only", b2_only: None}
        library = SimpleNamespace(
            audio_info=lambda track: SimpleNamespace(storage_path=paths[track]) if track in paths else None
        )
        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter
        request = self.request(app, {"sid": "canary-session"})
        with (
            patch.object(server, "get_library", return_value=library),
            patch.object(server.audio_security, "enabled", return_value=False),
            patch.object(server.audio_store, "create_audio_lease", side_effect=lambda path: {"url": f"/storage/v1/object/sign/{path}"}) as fallback,
            patch.dict("os.environ", {
                "VERVFY_B2_ENABLED": "1",
                "VERVFY_B2_ACCOUNT_ALLOWLIST": "a",
                "VERVFY_B2_OFFLINE_ENABLED": "1",
            }),
        ):
            ready_response = server.track_playback_lease(ready, request, {"id": "a"})
            self.assertIn(b'"provider": "b2"', ready_response.body)
            held_response = server.track_playback_lease("held", request, {"id": "a"})
            self.assertIn(b"/storage/v1/object/sign/supabase/held", held_response.body)
            fallback_response = server.track_playback_lease("supabase-only", request, {"id": "a"})
            self.assertIn(b"/storage/v1/object/sign/supabase/only", fallback_response.body)
            offline_response = server.track_playback_lease(b2_only, request, {"id": "a"}, purpose="offline")
            self.assertIn(b'"provider": "b2"', offline_response.body)
            self.assertIn(b"purpose=offline", offline_response.body)
            self.assertEqual(fallback.call_count, 2)

            del self.adapter.tracks[("a", b2_only)]
            with self.assertRaises(HTTPException) as unavailable:
                server.track_playback_lease(b2_only, request, {"id": "a"})
            self.assertEqual(unavailable.exception.status_code, 409)

    def test_degraded_supabase_track_does_not_fall_through_to_b2_or_inline_audio(self):
        server.audio_store.set_supabase_storage_available(False)
        library = SimpleNamespace(
            audio_info=lambda _track: SimpleNamespace(storage_path="supabase/path")
        )
        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter
        with patch.object(server, "get_library", return_value=library), patch.object(
            server.audio_security, "enabled", return_value=True
        ), patch.dict(
            "os.environ",
            {
                "VERVFY_B2_ENABLED": "1",
                "VERVFY_B2_ACCOUNT_ALLOWLIST": "someone-else",
            },
        ):
            with self.assertRaises(HTTPException) as unavailable:
                server.track_playback_lease(
                    "existing-track", self.request(app, {"sid": "sid"}), {"id": "a"}
                )

        self.assertEqual(unavailable.exception.status_code, 502)
        self.assertEqual(self.adapter.tracks, {})

    def test_postgres_quota_sqlstate_maps_to_explicit_quota_error(self):
        error = SimpleNamespace(orig=SimpleNamespace(sqlstate="54000"))
        with self.assertRaises(B2QuotaError):
            PostgresLedger._translate_policy_error(error)

    def test_track_copy_upload_uses_existing_bounded_audio_request_limit(self):
        limits = RequestSizeLimitMiddleware(
            app=lambda *_args: None,
            audio_bytes=50 * 1024 * 1024,
            image_bytes=5 * 1024 * 1024,
            overhead=64 * 1024,
        )
        self.assertEqual(
            limits.limit_for("/api/b2/objects/tracks/" + "a" * 64 + "/audio"),
            50 * 1024 * 1024 + 64 * 1024,
        )

    def test_owned_track_copy_plays_with_range_and_revokes_on_session_end(self):
        track_id = hashlib.sha256(DATA).hexdigest()
        server.audio_store.set_supabase_storage_available(False)
        library = SimpleNamespace(
            audio_info=lambda requested: (
                SimpleNamespace(size_bytes=len(DATA), storage_path="supabase/path")
                if requested == track_id
                else None
            )
        )
        session = {"user_id": "a", "sv": 1, "sid": "session-one"}

        def require_user(request: Request):
            if request.session.get("sid") != "session-one":
                raise HTTPException(401, "Not authenticated")
            return {"id": "a"}

        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter
        request = self.request(app, session)
        router = build_router(
            self.adapter,
            require_user=require_user,
            require_csrf=lambda: None,
            require_writes=lambda: None,
            library_factory=lambda _owner: library,
            b2_account_enabled=lambda owner: owner == "a",
        )
        app.include_router(
            router
        )
        upload_route = next(route for route in router.routes if route.path.endswith("/tracks/{track_id}/audio"))
        uploaded = asyncio.run(
            upload_route.endpoint(
                track_id=track_id,
                request=request,
                file=SyntheticUploadFile(DATA),
                user={"id": "a"},
                _csrf=None,
                _writers=None,
            )
        )
        self.assertEqual(uploaded["track_id"], track_id)

        with patch.object(server, "get_library", return_value=library), patch.object(
            server.audio_security, "enabled", return_value=True
        ), patch.dict(
            "os.environ",
            {"VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "a"},
        ):
            lease = server.track_playback_lease(track_id, request, {"id": "a"})
        self.assertEqual(lease.status_code, 200)
        from json import loads

        lease_data = loads(lease.body)
        self.assertEqual(lease_data["provider"], "b2")
        content_route = next(route for route in router.routes if route.path.endswith("/{object_id}/content"))
        from urllib.parse import parse_qs, urlsplit

        parsed = urlsplit(lease_data["url"])
        params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        request.scope["headers"] = [(b"range", b"bytes=2-5")]
        self.assertEqual(require_user(request), {"id": "a"})
        media = content_route.endpoint(
            object_id=parsed.path.split("/")[-2],
            expires=int(params["expires"]),
            purpose=params["purpose"],
            signature=params["signature"],
            session=params["session"],
            request=request,
            user={"id": "a"},
        )
        self.assertEqual((media.status_code, media.body), (206, DATA[2:6]))
        self.assertEqual(media.headers["content-range"], f"bytes 2-5/{len(DATA)}")

        # The current-session resolver rejects a revoked session; the lease also
        # binds the issuing session, so changing sid rejects the old capability.
        session["sid"] = "session-two"
        with self.assertRaises(HTTPException) as revoked:
            require_user(request)
        self.assertEqual(revoked.exception.status_code, 401)
        with self.assertRaises(HTTPException):
            content_route.endpoint(
                object_id=parsed.path.split("/")[-2],
                expires=int(params["expires"]),
                purpose=params["purpose"],
                signature=params["signature"],
                session=params["session"],
                request=request,
                user={"id": "a"},
            )

    def test_worker_admission_preserves_session_and_reserves_range(self):
        import json
        from urllib.parse import parse_qs, urlsplit

        track_id = hashlib.sha256(DATA).hexdigest()
        object_id = self.adapter.upload_for_track("a", track_id, DATA, "audio/mpeg")
        session = {"sid": "worker-session"}
        app = FastAPI()
        app.state.b2_storage_adapter = self.adapter

        def require_user(request):
            if request.session.get("sid") != "worker-session":
                raise HTTPException(401, "Not authenticated")
            return {"id": "a"}

        router = build_router(
            self.adapter,
            require_user=require_user,
            require_csrf=lambda: None,
            require_writes=lambda: None,
            library_factory=lambda _owner: SimpleNamespace(),
            b2_account_enabled=lambda owner: owner == "a",
        )
        app.include_router(router)
        request = self.request(app, session)
        lease_route = next(route for route in router.routes if route.path.endswith("/{object_id}/lease"))
        lease_response = lease_route.endpoint(request, str(object_id), "playback", {"id": "a"})
        lease = json.loads(lease_response.body)
        params = {key: values[0] for key, values in parse_qs(urlsplit(lease["url"]).query).items()}

        admission_route = next(route for route in router.routes if route.path.endswith("/{object_id}/worker-admission"))
        request.scope["headers"] = [(b"range", b"bytes=2-5")]
        response = admission_route.endpoint(
            object_id=str(object_id),
            expires=int(params["expires"]),
            purpose=params["purpose"],
            signature=params["signature"],
            session=params["session"],
            request=request,
            user={"id": "a"},
        )

        payload = json.loads(response.body)
        self.assertEqual(payload["object_id"], str(object_id))
        self.assertEqual(payload["range"], [2, 5])
        self.assertEqual(payload["content_length"], 4)
        self.assertEqual(payload["status"], 206)
        self.assertEqual(self.adapter.admissions, [("a", 4, "playback")])
        self.assertEqual(response.headers["cache-control"], "private, no-store")

        with patch.dict("os.environ", {"VERVFY_B2_OFFLINE_ENABLED": "1"}):
            offline_response = lease_route.endpoint(
                request, str(object_id), "offline", {"id": "a"}
            )
            offline_lease = json.loads(offline_response.body)
            offline_params = {
                key: values[0]
                for key, values in parse_qs(urlsplit(offline_lease["url"]).query).items()
            }
            request = self.request(app, session)
            offline_admission = admission_route.endpoint(
                object_id=str(object_id),
                expires=int(offline_params["expires"]),
                purpose=offline_params["purpose"],
                signature=offline_params["signature"],
                session=offline_params["session"],
                request=request,
                user={"id": "a"},
            )
            offline_payload = json.loads(offline_admission.body)
            self.assertEqual(offline_payload["status"], 200)
            self.assertIsNone(offline_payload["range"])
            self.assertEqual(offline_payload["content_length"], len(DATA))
            self.assertEqual(self.adapter.admissions[-1], ("a", len(DATA), "offline"))

            partial_scope = dict(request.scope, headers=[(b"range", b"bytes=0-3")])
            partial_request = Request(partial_scope)
            with self.assertRaises(HTTPException) as partial_offline:
                admission_route.endpoint(
                    object_id=str(object_id),
                    expires=int(offline_params["expires"]),
                    purpose=offline_params["purpose"],
                    signature=offline_params["signature"],
                    session=offline_params["session"],
                    request=partial_request,
                    user={"id": "a"},
                )
            self.assertEqual(partial_offline.exception.status_code, 416)

        session["sid"] = "revoked-session"
        with self.assertRaises(HTTPException) as revoked:
            admission_route.endpoint(
                object_id=str(object_id),
                expires=int(params["expires"]),
                purpose=params["purpose"],
                signature=params["signature"],
                session=params["session"],
                request=request,
                user={"id": "a"},
            )
        self.assertEqual(revoked.exception.status_code, 403)
        # Playback and complete-object offline admissions succeeded; the revoked
        # follow-up must not add a third provider admission.
        self.assertEqual(len(self.adapter.admissions), 2)

    def test_upload_quota_error_is_http_413_and_never_hidden_as_provider_failure(self):
        track_id = hashlib.sha256(DATA).hexdigest()
        library = SimpleNamespace(
            audio_info=lambda requested: SimpleNamespace(size_bytes=len(DATA))
            if requested == track_id
            else None
        )
        self.adapter.upload_for_track = lambda *_args: (_ for _ in ()).throw(
            B2QuotaError("shared quota reached")
        )
        app = FastAPI()
        router = build_router(
            self.adapter,
            require_user=lambda: {"id": "a"},
            require_csrf=lambda: None,
            require_writes=lambda: None,
            library_factory=lambda _owner: library,
            b2_account_enabled=lambda owner: owner == "a",
        )
        route = next(route for route in router.routes if route.path.endswith("/tracks/{track_id}/audio"))
        with self.assertRaises(HTTPException) as result:
            asyncio.run(
                route.endpoint(
                    track_id=track_id,
                    request=self.request(app),
                    file=SyntheticUploadFile(DATA),
                    user={"id": "a"},
                    _csrf=None,
                    _writers=None,
                )
            )
        self.assertEqual(result.exception.status_code, 413)

    def test_new_account_upload_routes_to_b2_even_during_supabase_outage(self):
        from fastapi import BackgroundTasks

        track = SimpleNamespace(
            id="fallback-track", title="Song", artist="Artist", album="Album",
            duration=1, custom_lyrics=None, has_cover=True,
            cover_source="embedded", cover_url=None, media_version=uuid.uuid4(),
            embedded_cover_data=b"synthetic-embedded-art", cover_checked_at=None,
            embedded_cover_checked=True,
        )
        library = SimpleNamespace(
            add_upload_file=Mock(return_value=track), get=Mock(return_value=track)
        )
        self.adapter.upload_artwork_for_track = Mock(return_value=uuid.uuid4())
        request = self.request(FastAPI())
        with (
            patch.object(server, "get_library", return_value=library),
            patch.object(server, "run_in_threadpool", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            patch.object(server, "_upload_preflight", return_value=("fallback-track", 0, 0, False)),
            patch.object(server, "async_uploads", False),
            patch.object(server, "schedule_cover_resolution"),
            patch.dict("os.environ", {
                "VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "some-other-account",
            }),
        ):
            request.app.state.b2_storage_adapter = self.adapter
            server.audio_store.set_supabase_storage_available(False)
            result = asyncio.run(server.upload_track(
                request, BackgroundTasks(), SyntheticUploadFile(DATA), {"id": "a"}, None
            ))

        self.assertEqual(result["id"], "fallback-track")
        self.assertEqual(library.add_upload_file.call_count, 1)
        self.assertIs(library.add_upload_file.call_args_list[0].kwargs["b2_adapter"], self.adapter)
        self.adapter.upload_artwork_for_track.assert_called_once_with(
            "a", "fallback-track", b"synthetic-embedded-art",
            expected_version=track.media_version, source="embedded",
        )

    def test_library_upload_does_not_fallback_around_b2_quota(self):
        from fastapi import BackgroundTasks

        library = SimpleNamespace(
            add_upload_file=Mock(side_effect=B2QuotaError("shared quota reached"))
        )
        request = self.request(FastAPI())
        with (
            patch.object(server, "get_library", return_value=library),
            patch.object(server, "run_in_threadpool", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            patch.object(server, "_upload_preflight", return_value=("track", 0, 0, False)),
            patch.object(server, "async_uploads", False),
            patch.dict("os.environ", {
                "VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "a",
            }),
        ):
            request.app.state.b2_storage_adapter = self.adapter
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(server.upload_track(
                    request, BackgroundTasks(), SyntheticUploadFile(DATA), {"id": "a"}, None
                ))
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(library.add_upload_file.call_count, 1)

    def test_library_upload_does_not_fallback_after_ambiguous_b2_failure(self):
        from fastapi import BackgroundTasks

        library = SimpleNamespace(
            add_upload_file=Mock(side_effect=B2Error("upload completion unknown"))
        )
        request = self.request(FastAPI())
        with (
            patch.object(server, "get_library", return_value=library),
            patch.object(server, "run_in_threadpool", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            patch.object(server, "_upload_preflight", return_value=("track", 0, 0, False)),
            patch.object(server, "async_uploads", False),
            patch.dict("os.environ", {
                "VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "a",
            }),
        ):
            request.app.state.b2_storage_adapter = self.adapter
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(server.upload_track(
                    request, BackgroundTasks(), SyntheticUploadFile(DATA), {"id": "a"}, None
                ))
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(library.add_upload_file.call_count, 1)



def test_normal_upload_and_seek_during_402(tmp_path, monkeypatch):
    import json
    from urllib.parse import urlsplit, parse_qsl
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db import Base, User
    from library import Library, make_placeholder_cover
    from fastapi import BackgroundTasks

    engine = create_engine(f"sqlite:///{tmp_path}/library.db")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(User(id="a", username="a", username_key="a", password_hash="test", created_at=1))
    from contextlib import contextmanager

    @contextmanager
    def tenant_session(owner):
        with sessions() as session:
            session.info["tenant_id"] = owner
            yield session

    monkeypatch.setattr("library.tenant_session", tenant_session)
    monkeypatch.setenv("VERVFY_B2_ENABLED", "1")
    monkeypatch.setenv("VERVFY_B2_ACCOUNT_ALLOWLIST", "a")
    monkeypatch.setattr(server, "async_uploads", True)
    async def run_inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(server, "run_in_threadpool", run_inline)
    monkeypatch.setattr(server.audio_store, "enabled", lambda: True)
    monkeypatch.setattr(server, "_require_private_upload_storage", Mock(side_effect=server.audio_store.SupabaseStoragePaymentRequired("402")))
    monkeypatch.setattr("storage_lifecycle.retained_bytes", lambda owner: 0)
    monkeypatch.setattr(
        "storage_lifecycle.retained_bytes_for_session",
        lambda owner, session: 0,
    )
    monkeypatch.setattr(Library, "_read_metadata_path", lambda *args: ("Song","Artist","Album",1,make_placeholder_cover("Song"),False))
    adapter = SyntheticAdapter()
    digest = hashlib.sha256(DATA).hexdigest()
    adapter.upload = lambda owner, data, mime, **kwargs: adapter.upload_for_track(owner, digest, data, mime)
    adapter.link_ready_track = Mock()
    app = FastAPI()
    app.state.b2_storage_adapter = adapter
    request = B2ApplicationIntegrationTests.request(app, {"sid":"session-one"})
    try:
        server._verify_supabase_storage_at_startup()
        result = asyncio.run(server.upload_track(request, BackgroundTasks(), SyntheticUploadFile(DATA), {"id":"a"}, None))
        assert result["id"] == digest
        adapter.link_ready_track.assert_called_once()
        assert Library("a").audio_info(digest).storage_path is None
        lease = json.loads(server.track_playback_lease(digest, request, {"id":"a"}).body)
        parsed = urlsplit(lease["url"])
        route = next(r for r in build_router(adapter).routes if r.path.endswith("/content"))
        params = dict(parse_qsl(parsed.query))
        params["expires"] = int(params["expires"])
        for headers, status, data in [([],200,DATA), ([(b"range",b"bytes=2-5")],206,DATA[2:6])]:
            request = Request(dict(request.scope, headers=headers))
            response = route.endpoint(parsed.path.split("/")[-2], request=request, user={"id":"a"}, **params)
            assert (response.status_code, response.body) == (status,data)
    finally:
        server.audio_store.set_supabase_storage_available(True)
        engine.dispose()
