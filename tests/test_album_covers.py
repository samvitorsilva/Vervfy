from __future__ import annotations

import os
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker, undefer

os.environ.setdefault("VERVFY_SECRET_KEY", "test-only-vervfy-session-secret")

import library
from db import Base, TrackRecord, User


class AlbumCoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.sessions() as session:
            session.add_all(
                [
                    User(
                        id="album-user-a",
                        username="album-a",
                        username_key="album-a",
                        password_hash="test",
                        created_at=1,
                    ),
                    User(
                        id="album-user-b",
                        username="album-b",
                        username_key="album-b",
                        password_hash="test",
                        created_at=1,
                    ),
                ]
            )
            session.add_all(
                [
                    self.track("placeholder", "album-user-a", "Artist", "Album", "placeholder"),
                    self.track("owned", "album-user-a", "Artist", "Album", "user"),
                    self.track("embedded", "album-user-a", "Artist", "Album", "embedded"),
                    self.track("other-artist", "album-user-a", "Other Artist", "Album", "placeholder"),
                    self.track("other-album", "album-user-a", "Artist", "Other Album", "placeholder"),
                    self.track("other-user", "album-user-b", "Artist", "Album", "placeholder"),
                    self.track("no-album", "album-user-a", "Artist", "", "placeholder"),
                ]
            )
            session.commit()

        @contextmanager
        def tenant_session(user_id: str):
            del user_id
            session = self.sessions()
            try:
                yield session
            finally:
                session.close()

        self.tenant_patch = patch.object(library, "tenant_session", side_effect=tenant_session)
        self.tenant_patch.start()

    @staticmethod
    def track(track_id: str, user_id: str, artist: str, album: str, source: str):
        return TrackRecord(
            id=track_id,
            user_id=user_id,
            filename=f"{track_id}.mp3",
            title=track_id,
            artist=artist,
            album=album,
            duration=1,
            has_cover=source != "placeholder",
            cover_source=source,
            cover_data=b"existing",
        )

    def tearDown(self) -> None:
        self.tenant_patch.stop()
        self.engine.dispose()

    def test_album_cover_skips_user_covers_until_explicit_confirmation(self) -> None:
        album_library = library.Library("album-user-a")
        updated = album_library.set_album_user_cover("placeholder", b"new-cover")
        self.assertEqual(updated, 2)

        with self.sessions() as session:
            tracks = {
                track.id: track
                for track in session.scalars(
                    select(TrackRecord).options(undefer(TrackRecord.cover_data))
                ).all()
            }
        self.assertEqual(tracks["placeholder"].cover_data, b"new-cover")
        self.assertEqual(tracks["embedded"].cover_data, b"new-cover")
        self.assertEqual(tracks["owned"].cover_data, b"existing")
        self.assertEqual(tracks["owned"].cover_source, "user")
        self.assertEqual(tracks["other-artist"].cover_data, b"existing")
        self.assertEqual(tracks["other-album"].cover_data, b"existing")
        self.assertEqual(tracks["other-user"].cover_data, b"existing")
        replaced = album_library.set_album_user_cover(
            "placeholder", b"confirmed-cover", replace_user_covers=True
        )
        self.assertEqual(replaced, 3)
        with self.sessions() as session:
            tracks = {
                track.id: track
                for track in session.scalars(
                    select(TrackRecord).options(undefer(TrackRecord.cover_data))
                ).all()
            }
        self.assertEqual(tracks["owned"].cover_data, b"confirmed-cover")
        self.assertEqual(tracks["other-artist"].cover_data, b"existing")
        self.assertEqual(tracks["other-user"].cover_data, b"existing")

    def test_cover_resolution_cooldown_can_be_forced(self) -> None:
        library_for_user = library.Library("album-user-a")

        self.assertTrue(library_for_user.claim_cover_resolution("placeholder"))
        self.assertFalse(library_for_user.claim_cover_resolution("placeholder"))
        self.assertFalse(
            library_for_user.claim_cover_resolution("placeholder", force=True)
        )
        with self.sessions() as session:
            row = session.get(
                TrackRecord, {"id": "placeholder", "user_id": "album-user-a"}
            )
            row.cover_checked_at = datetime.now(UTC) - timedelta(minutes=2)
            session.commit()
        self.assertTrue(
            library_for_user.claim_cover_resolution("placeholder", force=True)
        )

        with self.sessions() as session:
            checked_at = session.get(
                TrackRecord, {"id": "placeholder", "user_id": "album-user-a"}
            ).cover_checked_at
        self.assertIsNotNone(checked_at)
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        self.assertGreater(
            checked_at,
            datetime.now(UTC) - timedelta(minutes=1),
        )

    def test_embedded_cover_uses_range_then_falls_back_to_full_file(self) -> None:
        track_library = library.Library("album-user-a")
        audio_size = 3 * 1024 * 1024
        with (
            patch.object(
                track_library,
                "audio_info",
                return_value=("song.mp3", audio_size, "album-user-a/song.mp3"),
            ),
            patch.object(
                library.audio_store, "read_range", return_value=b"first slice"
            ) as read_range,
            patch("cover_art.embedded_cover", side_effect=[None, b"cover"]),
            patch.object(library.audio_store, "download_to_file") as download,
        ):
            result = track_library.embedded_cover("track-id")

        self.assertEqual(result, b"cover")
        read_range.assert_called_once_with(
            "album-user-a/song.mp3", 0, 2 * 1024 * 1024 - 1
        )
        download.assert_called_once()

    def test_b2_embedded_cover_lookup_stays_within_the_bounded_prefix(self) -> None:
        track_library = library.Library("album-user-a")
        adapter = Mock()
        adapter.track_audio_prefix.return_value = b"first slice"
        with (
            patch.object(
                track_library,
                "audio_info",
                return_value=("song.mp3", 3 * 1024 * 1024, None),
            ),
            patch("cover_art.embedded_cover", return_value=None),
            patch.object(library.audio_store, "download_to_file") as download,
        ):
            result = track_library.embedded_cover("track-id", b2_adapter=adapter)

        self.assertIsNone(result)
        adapter.track_audio_prefix.assert_called_once_with(
            "album-user-a", "track-id", 2 * 1024 * 1024
        )
        download.assert_not_called()

    def test_album_cover_requires_an_existing_track_and_non_empty_album(self) -> None:
        album_library = library.Library("album-user-a")
        self.assertEqual(
            album_library.set_album_user_cover("no-album", b"cover"),
            0,
        )
        self.assertIsNone(album_library.set_album_user_cover("missing", b"cover"))

    def test_custom_track_cover_uses_managed_immutable_storage_path(self) -> None:
        album_library = library.Library("album-user-a")
        managed_path = "covers/album-user-a/managed/unique-cover.jpg"
        with (
            patch.object(library.audio_store, "enabled", return_value=True),
            patch.object(library.storage_lifecycle, "upload_bytes", return_value=managed_path) as upload,
            patch.object(library.storage_lifecycle, "bound_transaction"),
        ):
            track = album_library.set_user_cover("placeholder", b"normalized-jpeg")

        self.assertEqual(track.cover_source, "user")
        self.assertEqual(track.cover_path, managed_path)
        upload.assert_called_once_with("album-user-a", "track-cover", b"normalized-jpeg")
        with self.sessions() as session:
            row = session.scalar(
                select(TrackRecord)
                .options(undefer(TrackRecord.cover_data))
                .where(TrackRecord.id == "placeholder", TrackRecord.user_id == "album-user-a")
            )
        self.assertIsNone(row.cover_data)
        self.assertEqual(row.cover_path, managed_path)

    def test_removing_track_preserves_a_cover_shared_with_other_tracks(self) -> None:
        with self.sessions() as session:
            for track_id in ("placeholder", "embedded"):
                row = session.get(
                    TrackRecord,
                    {"id": track_id, "user_id": "album-user-a"},
                )
                row.cover_path = "covers/album-user-a/albums/shared.jpg"
            session.commit()

        album_library = library.Library("album-user-a")
        with patch.object(library.audio_store, "delete_quietly") as delete:
            self.assertTrue(album_library.remove("placeholder"))

        delete.assert_not_called()
        with self.sessions() as session:
            remaining = session.get(
                TrackRecord,
                {"id": "embedded", "user_id": "album-user-a"},
            )
        self.assertEqual(
            remaining.cover_path,
            "covers/album-user-a/albums/shared.jpg",
        )


if __name__ == "__main__":
    unittest.main()
