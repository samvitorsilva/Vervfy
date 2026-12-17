from __future__ import annotations

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import upload_worker


class UploadWorkerCoverTests(unittest.TestCase):
    def test_staged_upload_reuses_embedded_artwork_check(self) -> None:
        job = SimpleNamespace(
            status="pending",
            storage_path="staged/audio",
            filename="Artist - Song.mp3",
            cover_data=None,
            processing_token=None,
            attempts=0,
        )
        session = Mock()
        session.scalar.return_value = job
        track = SimpleNamespace(id="track-1", embedded_cover_checked=True)
        library = Mock()
        library.add_upload_file.return_value = track
        resolved: dict[str, object] = {}

        async def capture_resolution(user_id: str, track_id: str, **kwargs) -> None:
            resolved.update(kwargs)

        with (
            patch.object(upload_worker.storage_lifecycle, "require_storage_writes_enabled"),
            patch.object(upload_worker.storage_lifecycle, "bound_transaction"),
            patch.object(upload_worker.storage_lifecycle, "download_staged"),
            patch.object(
                upload_worker, "tenant_session", return_value=nullcontext(session)
            ),
            patch.object(upload_worker, "Library", return_value=library),
            patch.object(upload_worker, "_complete_artwork", return_value=True),
            patch.object(upload_worker, "resolve_cover", side_effect=capture_resolution),
        ):
            self.assertTrue(upload_worker.process("job-1", "user-1"))

        self.assertTrue(resolved["embedded_checked"])
        self.assertTrue(resolved["prefer_audiodb"])
        self.assertIs(
            resolved["lookup_audiodb"],
            upload_worker.audiodb_queue.lookup_track_cover,
        )


if __name__ == "__main__":
    unittest.main()
