from __future__ import annotations

import os
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("VERVFY_SECRET_KEY", "test-only-vervfy-session-secret")

import library
import server


class FakeLibrary:
    def __init__(self, storage_path: str | None) -> None:
        self.info = SimpleNamespace(
            filename="test.mp3",
            size_bytes=1234,
            storage_path=storage_path,
        )
        self.track = SimpleNamespace(
            id="track-id",
            title="Test track",
            artist="Test artist",
            album="Test album",
            duration=12,
            custom_lyrics=None,
            has_cover=False,
            cover_source="placeholder",
            cover_url=None,
            audio_data=b"must not be serialized",
        )
        self.migration_path = "user-a/track-id.mp3"
        self.ensure_calls = 0
        self.read_range = MagicMock(side_effect=self._read_range)

    def audio_info(self, track_id: str):
        return self.info if track_id == "track-id" else None

    def _read_range(self, track_id: str, start: int, end: int) -> bytes:
        if track_id != "track-id":
            raise FileNotFoundError(track_id)
        data, _filename = self.audio_bytes(track_id)
        return data[start : end + 1]

    def list_tracks(self):
        return [self.track]

    def ensure_audio_storage(self, track_id: str) -> str:
        self.ensure_calls += 1
        self.info.storage_path = self.migration_path
        return self.migration_path


class TrackAudioRedirectTests(unittest.TestCase):
    def setUp(self) -> None:
        # These tests exercise the legacy Supabase trial independently of B2.
        b2_disabled = patch.dict(os.environ, {"VERVFY_B2_ENABLED": "0"})
        b2_disabled.start()
        self.addCleanup(b2_disabled.stop)
        self.client = TestClient(server.app)
        self.library = FakeLibrary("user-a/track-id.mp3")
        self.library_patch = patch.object(
            server, "get_library", return_value=self.library
        )
        self.library_patch.start()
        self.user_override = patch.dict(
            server.app.dependency_overrides,
            {server.require_api_user: lambda: {"id": "user-a"}},
        )
        self.user_override.start()

    def tearDown(self) -> None:
        self.user_override.stop()
        self.library_patch.stop()
        server.app.dependency_overrides.clear()

    def test_storage_track_redirects_without_proxying_range_bytes(self) -> None:
        with patch.object(
            server.audio_store,
            "create_signed_url",
            return_value="https://project.supabase.co/storage/v1/object/sign/songs/audio?token=x",
        ) as create_signed_url, patch.object(
            self.library, "ensure_audio_storage"
        ) as ensure_audio_storage:
            response = self.client.get(
                "/api/tracks/track-id/stream",
                headers={"Range": "bytes=100-199"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["location"],
            "https://project.supabase.co/storage/v1/object/sign/songs/audio?token=x",
        )
        self.assertEqual(response.content, b"")
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        create_signed_url.assert_called_once_with("user-a/track-id.mp3")
        ensure_audio_storage.assert_not_called()

    def test_legacy_track_is_lazily_migrated_before_redirect(self) -> None:
        self.library.info.storage_path = None
        with patch.object(
            server.audio_store,
            "create_signed_url",
            return_value="https://project.supabase.co/storage/v1/object/sign/songs/audio?token=x",
        ) as create_signed_url, patch.object(
            server.audio_store, "upload"
        ) as upload:
            response = self.client.get(
                "/api/tracks/track-id/stream", follow_redirects=False
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.content, b"")
        self.assertEqual(self.library.ensure_calls, 1)
        upload.assert_not_called()
        create_signed_url.assert_called_once_with("user-a/track-id.mp3")

    def test_legacy_track_remains_range_playable_while_storage_writes_paused(
        self,
    ) -> None:
        self.library.info.storage_path = None
        self.library.info.size_bytes = 10
        self.library.read_range = MagicMock(return_value=b"2345")
        with (
            patch.dict(os.environ, {"VERVFY_STORAGE_WRITES_PAUSED": "1"}),
            patch.object(self.library, "ensure_audio_storage") as ensure_audio_storage,
            patch.object(
                server.audio_store, "create_signed_url"
            ) as create_signed_url,
        ):
            response = self.client.get(
                "/api/tracks/track-id/stream",
                headers={"Range": "bytes=2-5"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"2345")
        self.assertEqual(response.headers["content-range"], "bytes 2-5/10")
        self.library.read_range.assert_called_once_with("track-id", 2, 5)
        ensure_audio_storage.assert_not_called()
        create_signed_url.assert_not_called()

    def test_stream_requires_authentication(self) -> None:
        server.app.dependency_overrides.pop(server.require_api_user)
        response = self.client.get("/api/tracks/track-id/stream")
        self.assertEqual(response.status_code, 401)

    def test_track_list_does_not_serialize_audio_and_is_not_cached(self) -> None:
        response = self.client.get("/api/tracks")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertNotIn("audio_data", response.text)
        self.assertNotIn("must not be serialized", response.text)

    def test_lease_requires_owned_existing_storage_and_never_migrates(self) -> None:
        with patch.dict(os.environ, {"VERVFY_ENVIRONMENT": "test", "VERVFY_AUDIO_SECURITY_HARDENING": "1"}), patch.object(
            server.audio_store, "create_audio_lease", return_value={"url": "https://example.test/storage/v1/object/sign/audio", "serverTime": 10, "expiresAt": 910}
        ) as signer:
            response = self.client.get("/api/tracks/track-id/playback-lease")
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["cache-control"])
            signer.assert_called_once_with("user-a/track-id.mp3")
            signer.reset_mock()
            self.assertEqual(self.client.get("/api/tracks/not-owned/playback-lease").status_code, 404)
            signer.assert_not_called()
            self.library.info.storage_path = None
            self.assertEqual(self.client.get("/api/tracks/track-id/playback-lease").status_code, 409)
            self.assertEqual(self.library.ensure_calls, 0)
            signer.assert_not_called()

    def test_lease_is_unavailable_without_trial_and_requires_auth(self) -> None:
        with patch.dict(os.environ, {"VERVFY_AUDIO_SECURITY_HARDENING": "0"}):
            self.assertEqual(self.client.get("/api/tracks/track-id/playback-lease").status_code, 404)
        server.app.dependency_overrides.pop(server.require_api_user)
        self.assertEqual(self.client.get("/api/tracks/track-id/playback-lease").status_code, 401)

    def test_trial_legacy_stream_never_migrates_even_with_writers_enabled(self) -> None:
        self.library.info.storage_path = None
        self.library.audio_bytes = lambda _id: (b"0123456789", "test.mp3")
        with patch.dict(os.environ, {"VERVFY_ENVIRONMENT": "test", "VERVFY_AUDIO_SECURITY_HARDENING": "1", "VERVFY_STORAGE_WRITES_PAUSED": "0"}), patch.object(server.audio_store, "create_audio_lease") as signer:
            response = self.client.get("/api/tracks/track-id/stream", headers={"Range": "bytes=2-5"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"2345")
        self.library.read_range.assert_called_once_with("track-id", 2, 5)
        self.assertEqual(self.library.ensure_calls, 0)
        signer.assert_not_called()

    def test_production_canary_is_account_scoped_for_listing_and_issuance(self) -> None:
        with patch.dict(os.environ, {"VERVFY_ENVIRONMENT": "production", "VERVFY_AUDIO_SECURITY_HARDENING": "canary", "VERVFY_AUDIO_SECURITY_CANARY_USERS": "other-account"}):
            self.assertIsNone(self.client.get("/api/tracks").json()["tracks"][0]["lease_url"])
            self.assertEqual(self.client.get("/api/tracks/track-id/playback-lease").status_code, 404)
        with patch.dict(os.environ, {"VERVFY_ENVIRONMENT": "production", "VERVFY_AUDIO_SECURITY_HARDENING": "canary", "VERVFY_AUDIO_SECURITY_CANARY_USERS": "user-a"}):
            self.assertEqual(self.client.get("/api/tracks").json()["tracks"][0]["lease_url"], "/api/tracks/track-id/playback-lease")


class LazyAudioMigrationTests(unittest.TestCase):
    def test_uploads_legacy_audio_then_saves_managed_path(self) -> None:
        first_session = MagicMock()
        first_session.execute.return_value.one_or_none.return_value = (
            "song.mp3", None, 0,
        )
        first_session.scalar.return_value = b"audio bytes"
        second_session = MagicMock()
        second_session.execute.return_value.rowcount = 1
        managed_path = "managed/user-a/audio/immutable-object"

        with (
            patch.object(library, "tenant_session", side_effect=[
                nullcontext(first_session), nullcontext(second_session),
            ]),
            patch.object(library.storage_lifecycle, "bound_transaction"),
            patch.object(library.storage_lifecycle, "upload_bytes", return_value=managed_path) as upload,
        ):
            path = library.Library("user-a").ensure_audio_storage("track-id")

        self.assertEqual(path, managed_path)
        upload.assert_called_once_with("user-a", "audio", b"audio bytes", "audio/mpeg", "mp3")
        second_session.commit.assert_called_once()

    def test_does_not_read_legacy_audio_when_storage_path_exists(self) -> None:
        session = MagicMock()
        session.execute.return_value.one_or_none.return_value = (
            "song.mp3", "managed/user-a/audio/immutable-object", 0,
        )
        with (
            patch.object(library, "tenant_session", return_value=nullcontext(session)),
            patch.object(library.storage_lifecycle, "bound_transaction"),
            patch.object(library.storage_lifecycle, "upload_bytes") as upload,
        ):
            path = library.Library("user-a").ensure_audio_storage("track-id")

        self.assertEqual(path, "managed/user-a/audio/immutable-object")
        session.scalar.assert_not_called()
        upload.assert_not_called()

    def test_does_not_save_path_when_upload_fails(self) -> None:
        session = MagicMock()
        session.execute.return_value.one_or_none.return_value = ("song.mp3", None, 0)
        session.scalar.return_value = b"audio bytes"
        with (
            patch.object(library, "tenant_session", return_value=nullcontext(session)),
            patch.object(library.storage_lifecycle, "bound_transaction"),
            patch.object(library.storage_lifecycle, "upload_bytes", side_effect=library.audio_store.StorageError("storage failed")),
            self.assertRaises(library.audio_store.StorageError),
        ):
            library.Library("user-a").ensure_audio_storage("track-id")

        self.assertEqual(session.execute.call_count, 1)
        session.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
