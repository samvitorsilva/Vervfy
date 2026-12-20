from __future__ import annotations

import socket
import struct
import tempfile
import unittest
import wave
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

import audio_store
from db import Base, TrackRecord, User
from library import Library, _same_recording_metadata, make_placeholder_cover


def silent_wav() -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8_000)
        audio.writeframes(struct.pack("<h", 0) * 800)
    return output.getvalue()


class UploadMetadataTests(unittest.TestCase):
    def test_library_rejects_executable_double_extension_before_reading_file(self) -> None:
        self.assertIsNone(
            Library("test-user").add_upload_file(
                "song.jsp.mp3", "/path/that/must/not/be/read"
            )
        )

    def test_upload_skips_a_differently_encoded_duplicate_recording(self) -> None:
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions() as session:
            session.add(
                User(
                    id="test-user",
                    username="test-user",
                    username_key="test-user",
                    password_hash="test",
                    created_at=1,
                )
            )
            session.add(
                TrackRecord(
                    id="existing",
                    user_id="test-user",
                    filename="existing.mp3",
                    title="Beyoncé—Song",
                    artist="Strings & Hearts",
                    album="Sunrise",
                    duration=180,
                    has_cover=False,
                    cover_source="placeholder",
                    size_bytes=1,
                )
            )
            session.commit()

        @contextmanager
        def tenant_session(user_id: str):
            self.assertEqual(user_id, "test-user")
            with sessions() as session:
                yield session

        try:
            with tempfile.NamedTemporaryFile(suffix=".wav") as audio_file:
                audio_file.write(b"different file encoding")
                audio_file.flush()
                with (
                    patch("library.tenant_session", side_effect=tenant_session),
                    patch.object(
                        Library,
                        "_read_metadata_path",
                        return_value=(
                            "beyonce song",
                            " strings & hearts ",
                            "different compilation",
                            182,
                            make_placeholder_cover("duplicate"),
                            False,
                        ),
                    ),
                    patch(
                        "library.track_id_for_file",
                        side_effect=AssertionError("precomputed digest was re-read"),
                    ),
                ):
                    result = Library("test-user").add_upload_file(
                        "different-copy.wav",
                        audio_file.name,
                        precomputed_track_id="f" * 64,
                    )

            self.assertIsNotNone(result)
            self.assertEqual(result.id, "existing")
            with sessions() as session:
                self.assertEqual(
                    len(session.scalars(select(TrackRecord)).all()),
                    1,
                )
        finally:
            engine.dispose()

    def test_new_audio_upload_requires_b2_before_persisting_a_track(self) -> None:
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions.begin() as session:
            session.add(
                User(
                    id="test-user",
                    username="test-user",
                    username_key="test-user",
                    password_hash="test",
                    created_at=1,
                )
            )

        @contextmanager
        def tenant_session(user_id: str):
            self.assertEqual(user_id, "test-user")
            with sessions() as session:
                yield session

        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3") as audio_file:
                audio_file.write(b"synthetic audio")
                audio_file.flush()
                with (
                    patch("library.tenant_session", side_effect=tenant_session),
                    patch.object(
                        Library,
                        "_read_metadata_path",
                        return_value=(
                            "Song",
                            "Artist",
                            "Album",
                            1,
                            make_placeholder_cover("Song"),
                            False,
                        ),
                    ),
                    self.assertRaises(audio_store.StorageError),
                ):
                    Library("test-user").add_upload_file(
                        "song.mp3",
                        audio_file.name,
                        precomputed_track_id="f" * 64,
                    )

            with sessions() as session:
                self.assertEqual(len(session.scalars(select(TrackRecord)).all()), 0)
        finally:
            engine.dispose()

    def test_duplicate_scan_reads_only_candidate_metadata(self) -> None:
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions() as session:
            session.add(
                User(
                    id="test-user",
                    username="test-user",
                    username_key="test-user",
                    password_hash="test",
                    created_at=1,
                )
            )
            session.add(
                TrackRecord(
                    id="existing",
                    user_id="test-user",
                    filename="existing.mp3",
                    title="Existing song",
                    artist="Existing artist",
                    album="Existing album",
                    duration=180,
                    has_cover=True,
                    cover_source="embedded",
                    custom_lyrics="x" * 100_000,
                )
            )
            session.commit()

        statements: list[str] = []
        event.listen(
            engine,
            "before_cursor_execute",
            lambda _conn, _cursor, statement, _params, _context, _many: statements.append(
                statement
            ),
        )
        try:
            with sessions() as session:
                result = Library("test-user")._find_duplicate_recording(
                    session, "Different song", "Different artist", 180
                )

            self.assertIsNone(result)
            self.assertEqual(len(statements), 1)
            self.assertIn(
                "SELECT tracks.id, tracks.title, tracks.artist, tracks.duration",
                statements[0],
            )
            self.assertNotIn("custom_lyrics", statements[0])
        finally:
            engine.dispose()

    def test_upload_preflight_uses_one_session_and_skips_aggregate_for_existing(self) -> None:
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions() as session:
            session.add(
                User(
                    id="test-user",
                    username="test-user",
                    username_key="test-user",
                    password_hash="test",
                    created_at=1,
                )
            )
            session.add(
                TrackRecord(
                    id="existing",
                    user_id="test-user",
                    filename="existing.mp3",
                    title="Existing",
                    artist="Artist",
                    album="Album",
                    duration=180,
                    has_cover=False,
                    size_bytes=1024,
                )
            )
            session.commit()

        @contextmanager
        def tenant_session(user_id: str):
            self.assertEqual(user_id, "test-user")
            with sessions() as session:
                yield session

        statements: list[str] = []
        event.listen(
            engine,
            "before_cursor_execute",
            lambda _conn, _cursor, statement, _params, _context, _many: statements.append(
                statement
            ),
        )
        try:
            with (
                patch("library.tenant_session", side_effect=tenant_session) as scoped,
                patch("library.audio_store.enabled", return_value=False),
            ):
                library = Library("test-user")
                self.assertEqual(library.upload_preflight("existing"), (0, 0, True))
                self.assertEqual(len(statements), 1)
                self.assertEqual(scoped.call_count, 1)

                statements.clear()
                scoped.reset_mock()
                self.assertEqual(library.upload_preflight("missing"), (1024, 1, False))
                self.assertEqual(len(statements), 2)
                self.assertEqual(scoped.call_count, 1)
        finally:
            engine.dispose()

    def test_duplicate_metadata_requires_same_title_artist_album_and_nearby_duration(self) -> None:
        existing = TrackRecord(
            id="existing",
            user_id="test-user",
            filename="existing.mp3",
            title="Beyoncé—Song",
            artist="Strings & Hearts",
            album="Sunrise",
            duration=180,
            has_cover=False,
            size_bytes=1,
        )

        self.assertTrue(
            _same_recording_metadata(
                existing,
                "beyonce song",
                " strings & hearts ",
                182,
            )
        )
        self.assertTrue(
            _same_recording_metadata(
                existing,
                "Beyoncé Song",
                "Strings & Hearts",
                180,
            )
        )
        self.assertFalse(
            _same_recording_metadata(
                existing,
                "Beyoncé Song",
                "Different Artist",
                180,
            )
        )
        self.assertFalse(
            _same_recording_metadata(
                existing,
                "Beyoncé Song",
                "Strings & Hearts",
                183,
            )
        )

    def test_placeholder_cover_uses_deterministic_aura_artwork(self) -> None:
        first = make_placeholder_cover("Aura song")
        second = make_placeholder_cover("Aura song")
        other = make_placeholder_cover("Another song")

        self.assertEqual(first.size, (512, 512))
        self.assertEqual(first.mode, "RGB")
        self.assertEqual(first.tobytes(), second.tobytes())
        self.assertNotEqual(first.tobytes(), other.tobytes())

    def test_unarted_upload_uses_filename_tags_and_placeholder_without_network(self) -> None:
        with (
            patch.object(httpx, "Client") as http_client,
            patch.object(httpx, "get") as http_get,
            patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network access")),
        ):
            metadata = Library("test-user")._read_metadata(
                "Fallback Artist - Fallback Song.wav",
                silent_wav(),
            )

        self.assertIsNotNone(metadata)
        title, artist, album, duration, cover, has_cover = metadata
        self.assertEqual((title, artist, album), ("Fallback Song", "Fallback Artist", "Unknown Album"))
        self.assertGreater(duration, 0)
        self.assertIsNotNone(cover)
        self.assertFalse(has_cover)
        http_client.assert_not_called()
        http_get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
