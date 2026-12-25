from __future__ import annotations

import os
import unittest
import uuid
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from starlette.background import BackgroundTasks
from starlette.requests import Request

os.environ.setdefault("VERVFY_SECRET_KEY", "test-only-vervfy-session-secret")

import auth
import server


def image_bytes(image_format: str, size: tuple[int, int] = (32, 32)) -> bytes:
    output = BytesIO()
    Image.new("RGB", size, (40, 120, 200)).save(output, format=image_format)
    return output.getvalue()


class FakeLibrary:
    def __init__(self, user_id: str):
        self.user_id = user_id
        self.tracks = {
            "owned-track": SimpleNamespace(
                id="owned-track",
                media_version=uuid.uuid4(),
                title="Owned track",
                artist="Test artist",
                album="Test album",
                duration=3.0,
                custom_lyrics=None,
                has_cover=False,
                cover_source="placeholder",
                cover_url=None,
                embedded_cover_checked=False,
                cover_checked_at=None,
            )
        } if user_id == "user-a" else {}

    def get(self, track_id: str):
        return self.tracks.get(track_id)

    def list_tracks(self):
        return list(self.tracks.values())

    def add_upload_file(self, filename, path, **kwargs):
        return self.get("owned-track")

    def cover_storage_path(self, track_id: str):
        track = self.get(track_id)
        return getattr(track, "cover_path", None) if track else None

    def set_user_cover(self, track_id: str, cover_data: bytes):
        track = self.get(track_id)
        if track is None:
            return None
        track.cover_data = cover_data
        track.has_cover = True
        track.cover_source = "user"
        return track

    def remove_user_cover(self, track_id: str):
        track = self.get(track_id)
        if track is None:
            return None
        track.has_cover = False
        track.cover_source = "placeholder"
        return track

    def mark_retained_cover(self, track_id: str, *, source: str):
        track = self.get(track_id)
        if track is None:
            return None
        track.has_cover = True
        track.cover_source = source
        track.cover_url = None
        return track

    def embedded_cover(self, track_id: str, *, b2_adapter=None):
        return b"embedded-cover" if self.get(track_id) else None

    def claim_cover_resolution(self, track_id: str, force: bool = False):
        return self.get(track_id) is not None

    def set_track_cover(
        self, track_id: str, cover_data: bytes, *, source: str, require_managed=False, expected_version=None
    ):
        self.require_managed_cover = require_managed
        track = self.get(track_id)
        if track is None:
            return None
        track.cover_data = cover_data
        track.has_cover = True
        track.cover_source = source
        return track

    def cover_jpeg(self, track_id: str, _size: int):
        return b"supabase-fallback"


class FakeB2ArtworkAdapter:
    def __init__(self, library):
        self.library = library
        self.uploads = []
        self.fail_read = False

    def existing_track_artwork(self, owner: str, track_id: str):
        return None

    def upload_artwork_for_track(self, owner: str, track_id: str, data: bytes, *, expected_version, source):
        self.library.mark_retained_cover(track_id, source=source)
        self.uploads.append((owner, track_id, data))
        return uuid.uuid4()

    def artwork_content_for_track(self, owner: str, track_id: str):
        from b2_storage import B2Error

        if self.fail_read:
            raise B2Error("No ready B2 artwork")
        return b"b2-webp", {
            "Content-Type": "image/webp",
            "Cache-Control": "private, no-store",
        }


class TrackCoverApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(server.app)
        self.user_id = "user-a"
        self.library = FakeLibrary(self.user_id)
        self.previous_adapter = getattr(server.app.state, "b2_storage_adapter", None)
        self.library_patch = patch.object(server, "get_library", side_effect=self.library_for_user)
        self.library_patch.start()
        # Cover API tests do not need a live listening-history database.
        # Keep the default recent-play query empty; individual ordering tests
        # install their own tenant_session result.
        empty_session = SimpleNamespace(
            execute=lambda *_args, **_kwargs: SimpleNamespace(all=lambda: [])
        )
        self.tenant_session_patch = patch.object(
            server, "tenant_session", side_effect=lambda _user_id: nullcontext(empty_session)
        )
        self.tenant_session_patch.start()
        self.user_override = patch.dict(
            server.app.dependency_overrides,
            {server.require_api_user: lambda: {"id": self.user_id}},
        )
        self.user_override.start()
        self.csrf_override = patch.dict(
            server.app.dependency_overrides,
            {auth.verify_api_csrf: lambda: None},
        )
        self.csrf_override.start()
        self.throttle_patch = patch.object(server.request_throttle, "allow", return_value=True)
        self.throttle_patch.start()

    def tearDown(self) -> None:
        self.throttle_patch.stop()
        self.tenant_session_patch.stop()
        self.csrf_override.stop()
        self.user_override.stop()
        self.library_patch.stop()
        server.app.state.b2_storage_adapter = self.previous_adapter
        server.app.dependency_overrides.clear()

    def library_for_user(self, user_id: str) -> FakeLibrary:
        if user_id == "user-a":
            return self.library
        return FakeLibrary(user_id)

    def test_authenticated_cover_url_changes_with_server_media_version(self) -> None:
        first = SimpleNamespace(id="owned-track", cover_url=None, media_version=uuid.uuid4())
        second = SimpleNamespace(id="owned-track", cover_url=None, media_version=uuid.uuid4())
        first_url = server._track_cover_url(first)
        second_url = server._track_cover_url(second)
        self.assertTrue(first_url.startswith("/api/tracks/owned-track/cover?v="))
        self.assertNotEqual(first_url, second_url)
        remote = SimpleNamespace(
            id="owned-track",
            cover_url="https://covers.example/image.jpg",
            media_version=uuid.uuid4(),
        )
        self.assertEqual(server._track_cover_url(remote), remote.cover_url)

    def test_requires_authentication(self) -> None:
        server.app.dependency_overrides.pop(server.require_api_user)
        uploaded = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.png", image_bytes("PNG"), "image/png")},
        )
        removed = self.client.delete("/api/tracks/owned-track/cover")
        self.assertEqual(uploaded.status_code, 401)
        self.assertEqual(removed.status_code, 401)

    def test_requires_csrf(self) -> None:
        server.app.dependency_overrides.pop(auth.verify_api_csrf)
        response = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.png", image_bytes("PNG"), "image/png")},
        )
        self.assertEqual(response.status_code, 403)

    def test_accepts_and_normalizes_valid_image(self) -> None:
        response = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.webp", image_bytes("WEBP", (1800, 1200)), "image/webp")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cover_source"], "user")
        with Image.open(BytesIO(self.library.get("owned-track").cover_data)) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.size, (600, 400))
            self.assertEqual(result.getexif(), {})

    def test_b2_artwork_uses_existing_cover_contract_and_authenticated_read(self) -> None:
        adapter = FakeB2ArtworkAdapter(self.library)
        server.app.state.b2_storage_adapter = adapter
        image = image_bytes("PNG", (80, 80))
        with patch.dict("os.environ", {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
            "VERVFY_B2_ARTWORK_ENABLED": "1",
        }, clear=False):
            uploaded = self.client.put(
                "/api/tracks/owned-track/cover",
                files={"file": ("cover.png", image, "image/png")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            self.assertEqual(uploaded.json()["provider"], "b2")
            self.assertEqual(len(adapter.uploads), 1)
            self.assertEqual(self.library.get("owned-track").cover_source, "user")

            fetched = self.client.get("/api/tracks/owned-track/cover")
            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.content, b"b2-webp")
            self.assertEqual(fetched.headers["content-type"], "image/webp")
            self.assertIn("no-store", fetched.headers["cache-control"])

    def test_b2_artwork_read_falls_back_to_existing_supabase_cover(self) -> None:
        adapter = FakeB2ArtworkAdapter(self.library)
        adapter.fail_read = True
        server.app.state.b2_storage_adapter = adapter
        with patch.dict("os.environ", {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
            "VERVFY_B2_ARTWORK_ENABLED": "1",
        }, clear=False):
            fetched = self.client.get("/api/tracks/owned-track/cover")
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.content, b"supabase-fallback")

    def test_b2_audio_embedded_cover_ignores_retired_artwork_flag(self) -> None:
        server.app.state.b2_storage_adapter = FakeB2ArtworkAdapter(self.library)
        with patch.dict("os.environ", {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
            "VERVFY_B2_ARTWORK_ENABLED": "0",
        }, clear=False):
            recovered = self.client.post(
                "/api/tracks/owned-track/cover/recover"
            )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        # Global B2 rollout retires the per-artwork flag; the global switch
        # remains authoritative (docs/b2-global-default-rollout.md).
        self.assertEqual(recovered.json()["provider"], "b2")

    def test_retry_and_recovery_use_owned_b2_audio_during_supabase_402(self):
        from mutagen.id3 import APIC, ID3

        import audio_store
        from library import Library

        audio = BytesIO()
        tags = ID3()
        tags.add(APIC(mime="image/png", type=3, data=image_bytes("PNG")))
        tags.save(audio)
        adapter = FakeB2ArtworkAdapter(self.library)
        server.app.state.b2_storage_adapter = adapter
        self.library.embedded_cover = Library.embedded_cover.__get__(self.library)
        self.library.audio_info = lambda track_id: ("track.mp3", len(audio.getvalue()), "legacy-path")
        self.library.claim_cover_resolution = lambda track_id, force: force
        with (
            patch.dict(os.environ, {"VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
                                    "VERVFY_B2_ARTWORK_ENABLED": "1"}),
            patch("library.Library", return_value=self.library),
            patch.object(adapter, "track_audio_prefix", create=True, return_value=audio.getvalue()) as read,
            patch.object(audio_store, "read_range", side_effect=audio_store.SupabaseStoragePaymentRequired("HTTP 402")) as legacy,
        ):
            for action in ("recover", "retry"):
                with self.subTest(action=action):
                    adapter.uploads.clear()
                    read.reset_mock()
                    result = self.client.post(f"/api/tracks/owned-track/cover/{action}")
                    self.assertEqual(result.status_code, 200, result.text)
                    read.assert_called_once_with("user-a", "owned-track", 2 * 1024 * 1024)
                    legacy.assert_not_called()
                    self.assertEqual(len(adapter.uploads), 1)
                    owner, track, picture = adapter.uploads[0]
                    self.assertEqual((owner, track), ("user-a", "owned-track"))
                    with Image.open(BytesIO(picture)) as recovered:
                        self.assertEqual(recovered.format, "JPEG")

    def test_recovery_conflict_preserves_selected_cover_without_fallback(self):
        from b2_storage import B2ArtworkConflict

        adapter = FakeB2ArtworkAdapter(self.library)
        server.app.state.b2_storage_adapter = adapter

        def edit_during_recovery(*args, **kwargs):
            self.library.set_user_cover("owned-track", b"selected")
            raise B2ArtworkConflict("Track changed")

        with (
            patch.dict(os.environ, {"VERVFY_B2_ENABLED": "1", "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
                                    "VERVFY_B2_ARTWORK_ENABLED": "1"}),
            patch.object(adapter, "upload_artwork_for_track", side_effect=edit_during_recovery),
            patch.object(self.library, "set_track_cover") as fallback,
        ):
            response = self.client.post("/api/tracks/owned-track/cover/recover")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.library.get("owned-track").cover_data, b"selected")
            fallback.assert_not_called()

    def test_remove_cover_returns_conflict_when_cover_changes_before_tombstone(self):
        from b2_storage import B2ArtworkConflict

        adapter = FakeB2ArtworkAdapter(self.library)
        server.app.state.b2_storage_adapter = adapter
        self.library.embedded_cover = lambda *args, **kwargs: None
        adapter.publish_artwork_tombstone = lambda *args: (
            self.library.set_user_cover("owned-track", b"new-user-cover"),
            (_ for _ in ()).throw(B2ArtworkConflict("concurrent edit")),
        )
        with patch.dict(os.environ, {
            "VERVFY_B2_ENABLED": "1",
            "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
            "VERVFY_B2_ARTWORK_ENABLED": "1",
        }):
            response = self.client.delete("/api/tracks/owned-track/cover")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.library.get("owned-track").cover_data, b"new-user-cover")

    def test_only_missing_b2_mapping_falls_back_to_legacy_path(self):
        import audio_store
        from b2_storage import B2QuotaError, B2TrackUnmapped
        from library import Library

        self.library.audio_info = lambda track_id: ("track.mp3", 100, "legacy-path")
        adapter = FakeB2ArtworkAdapter(self.library)
        with (
            patch.object(adapter, "track_audio_prefix", create=True) as read,
            patch.object(audio_store, "read_range", side_effect=audio_store.SupabaseStoragePaymentRequired("HTTP 402")) as legacy,
        ):
            read.side_effect = B2QuotaError("egress exhausted")
            with self.assertRaises(B2QuotaError):
                Library.embedded_cover(self.library, "owned-track", b2_adapter=adapter)
            legacy.assert_not_called()
            read.side_effect = B2TrackUnmapped("unmapped")
            with self.assertRaises(audio_store.SupabaseStoragePaymentRequired):
                Library.embedded_cover(self.library, "owned-track", b2_adapter=adapter)
            legacy.assert_called_once_with("legacy-path", 0, 99)

    def test_rejects_non_image_oversized_and_unsupported_format(self) -> None:
        non_image = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.png", b"not an image", "image/png")},
        )
        oversized = self.client.put(
            "/api/tracks/owned-track/cover",
            files={
                "file": (
                    "large.png",
                    b"x" * (5 * 1024 * 1024 + 1),
                    "image/png",
                )
            },
        )
        gif = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.gif", image_bytes("GIF"), "image/gif")},
        )
        huge_dimensions = self.client.put(
            "/api/tracks/owned-track/cover",
            files={
                "file": (
                    "dimensions.png",
                    image_bytes("PNG", (4000, 4000)),
                    "image/png",
                )
            },
        )
        self.assertEqual(non_image.status_code, 400)
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(gif.status_code, 400)
        self.assertEqual(huge_dimensions.status_code, 400)

    def test_rejects_executable_suffixes_and_extension_mismatch(self) -> None:
        for filename in ("cover.php.png", "cover.jsp", "cover.jpg"):
            with self.subTest(filename=filename):
                response = self.client.put(
                    "/api/tracks/owned-track/cover",
                    files={"file": (filename, image_bytes("PNG"), "image/png")},
                )
                self.assertEqual(response.status_code, 400)
        self.assertFalse(self.library.get("owned-track").has_cover)

    def test_cannot_change_another_users_track_and_delete_reverts(self) -> None:
        response = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.png", image_bytes("PNG"), "image/png")},
        )
        self.assertEqual(response.status_code, 200)
        self.user_id = "user-b"
        denied = self.client.put(
            "/api/tracks/owned-track/cover",
            files={"file": ("cover.png", image_bytes("PNG"), "image/png")},
        )
        self.assertEqual(denied.status_code, 404)
        self.user_id = "user-a"
        removed = self.client.delete("/api/tracks/owned-track/cover")
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.json()["cover_source"], "placeholder")

    def test_cover_lookup_schedules_the_shared_chain(self) -> None:
        audio_adapter = object()
        artwork_adapter = object()
        request = Request({
            "type": "http",
            "method": "GET",
            "path": "/api/tracks/covers",
            "headers": [],
            "query_string": b"",
            "app": server.app,
        })
        with (
            patch.object(server, "_b2_audio_adapter", return_value=audio_adapter),
            patch.object(server, "_b2_artwork_adapter", return_value=artwork_adapter),
            patch.object(server, "schedule_cover_resolution") as schedule,
        ):
            response = server.track_covers(
                BackgroundTasks(), request, {"id": "user-a"}
            )

        self.assertTrue(response["pending"])
        self.assertEqual(
            response["covers"]["owned-track"]["cover_url"],
            f"/api/tracks/owned-track/cover?v={self.library.get('owned-track').media_version}",
        )
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.args[1:], ("user-a", "owned-track"))
        self.assertIs(schedule.call_args.kwargs["b2_adapter"], audio_adapter)
        self.assertIs(schedule.call_args.kwargs["artwork_adapter"], artwork_adapter)

    def test_recently_played_missing_cover_is_scheduled_first(self) -> None:
        first = self.library.get("owned-track")
        first.artist = "A Artist"
        first.title = "A Track"
        played = SimpleNamespace(
            **{
                **vars(first),
                "id": "played-track",
                "artist": "Z Artist",
                "title": "Z Track",
            }
        )
        self.library.tracks[played.id] = played
        with (
            patch.object(server, "tenant_session") as tenant_session,
            patch.object(server, "_b2_audio_adapter", return_value=None),
            patch.object(server, "_b2_artwork_adapter", return_value=None),
            patch.object(server, "schedule_cover_resolution", return_value=True) as schedule,
        ):
            tenant_session.return_value.__enter__.return_value.execute.return_value.all.return_value = [
                ("played-track", 100.0)
            ]
            request = Request({
                "type": "http",
                "method": "GET",
                "path": "/api/tracks/covers",
                "headers": [],
                "query_string": b"",
                "app": server.app,
            })
            response = server.track_covers(
                BackgroundTasks(), request, {"id": "user-a"}
            )

        self.assertTrue(response["pending"])
        self.assertEqual(
            [call.args[2] for call in schedule.call_args_list],
            ["played-track", "owned-track"],
        )

    def test_embedded_cover_is_not_queued_or_overwritten(self) -> None:
        track = self.library.get("owned-track")
        track.has_cover = True
        track.cover_source = "embedded"
        with patch.object(server, "schedule_cover_resolution") as schedule:
            response = self.client.get("/api/tracks/covers")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["pending"])
        self.assertEqual(
            response.json()["covers"]["owned-track"]["cover_source"],
            "embedded",
        )
        schedule.assert_not_called()

    def test_storage_cover_redirects_without_proxying_bytes(self) -> None:
        self.library.get("owned-track").cover_path = (
            "covers/user-a/owned-track.jpg"
        )
        with patch.object(
            server.audio_store,
            "create_signed_url",
            return_value="https://project.supabase.co/storage/v1/object/sign/song.jpg",
        ) as create_signed_url:
            response = self.client.get(
                "/api/tracks/owned-track/cover",
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 307)
        self.assertEqual(
            response.headers["location"],
            "https://project.supabase.co/storage/v1/object/sign/song.jpg",
        )
        create_signed_url.assert_called_once_with(
            "covers/user-a/owned-track.jpg", expires_in=3600
        )
        self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_cover_lookup_returns_saved_remote_url(self) -> None:
        self.library.get("owned-track").cover_source = "musicbrainz"
        self.library.get("owned-track").cover_url = (
            "https://coverartarchive.org/release-group/example/front-500"
        )
        second = SimpleNamespace(
            **{
                **vars(self.library.get("owned-track")),
                "id": "owned-track-copy",
            }
        )
        self.library.tracks[second.id] = second
        with patch.object(server, "schedule_cover_resolution") as schedule:
            response = self.client.get("/api/tracks/covers")

        self.assertEqual(response.status_code, 200, response.text)
        covers = response.json()["covers"]
        self.assertEqual(
            covers["owned-track"]["cover_url"],
            "https://coverartarchive.org/release-group/example/front-500",
        )
        self.assertEqual(
            covers["owned-track-copy"]["cover_url"],
            "https://coverartarchive.org/release-group/example/front-500",
        )
        self.assertFalse(response.json()["pending"])
        schedule.assert_not_called()

    def test_upload_ignores_bulk_cover_override_and_schedules_lookup(self) -> None:
        with (
            patch.object(server, "async_uploads", False),
            patch.object(server, "_b2_audio_adapter", return_value=object()),
            patch.object(
                server,
                "_upload_preflight",
                return_value=("owned-track", 0, 0, True),
            ),
            patch.object(server, "schedule_cover_resolution") as schedule,
        ):
            response = self.client.post(
                "/api/library/upload",
                files={
                    "file": ("owned-track.wav", b"audio-data", "audio/wav"),
                    "cover": ("owned-cover.png", image_bytes("PNG"), "image/png"),
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["id"], "owned-track")
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.args[1:], ("user-a", "owned-track"))
        self.assertIn("lookup_audiodb", schedule.call_args.kwargs)

    def test_b2_upload_also_schedules_automatic_cover_lookup(self) -> None:
        audio_adapter = object()
        artwork_adapter = object()
        with (
            patch.object(server, "async_uploads", False),
            patch.object(
                server,
                "_upload_preflight",
                return_value=("owned-track", 0, 0, True),
            ),
            patch.object(server, "_b2_audio_adapter", return_value=audio_adapter),
            patch.object(server, "_b2_artwork_adapter", return_value=artwork_adapter),
            patch.object(server, "schedule_cover_resolution") as schedule,
            patch.dict(os.environ, {
                "VERVFY_B2_ENABLED": "1",
                "VERVFY_B2_ACCOUNT_ALLOWLIST": "user-a",
                "VERVFY_B2_ARTWORK_ENABLED": "1",
            }),
        ):
            response = self.client.post(
                "/api/library/upload",
                files={"file": ("owned-track.wav", b"audio-data", "audio/wav")},
            )

        self.assertEqual(response.status_code, 200, response.text)
        schedule.assert_called_once()
        self.assertIs(schedule.call_args.kwargs["b2_adapter"], audio_adapter)
        self.assertIs(schedule.call_args.kwargs["artwork_adapter"], artwork_adapter)

    def test_retry_endpoint_schedules_chain_for_owned_track_only(self) -> None:
        with patch.object(server, "schedule_cover_resolution") as schedule:
            response = self.client.post("/api/tracks/owned-track/cover/retry")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "queued")
        self.assertTrue(schedule.call_args.kwargs["force"])


if __name__ == "__main__":
    unittest.main()
