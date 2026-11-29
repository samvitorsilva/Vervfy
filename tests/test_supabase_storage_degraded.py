"""Supabase HTTP 402 degrades only Supabase file access, never its guards."""

import os
import unittest
from unittest.mock import patch

import httpx

import audio_store
import storage_lifecycle


class SupabaseStorageDegradedTests(unittest.TestCase):
    def setUp(self):
        audio_store.close_client()
        audio_store.set_supabase_storage_available(True)

    def tearDown(self):
        audio_store.close_client()
        audio_store.set_supabase_storage_available(True)

    def test_private_bucket_probe_identifies_402_while_degraded(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(402, text="billing unavailable")

        with (
            patch.object(audio_store, "_transport", httpx.MockTransport(respond)),
            patch.dict(
                os.environ,
                {
                    "SUPABASE_URL": "https://project.supabase.co",
                    "SUPABASE_SERVICE_KEY": "test-service-key",
                    "SUPABASE_BUCKET": "songs",
                },
            ),
        ):
            audio_store.set_supabase_storage_available(False)
            with self.assertRaises(audio_store.SupabaseStoragePaymentRequired):
                audio_store.bucket_is_private()

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/storage/v1/bucket/songs")

    def test_supabase_reads_and_cached_signed_urls_fail_closed(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200)

        audio_store.set_supabase_storage_available(False)
        with (
            patch.object(audio_store, "_guard_managed_read"),
            patch.object(audio_store, "_transport", httpx.MockTransport(respond)),
            patch.dict(
                os.environ,
                {
                    "SUPABASE_URL": "https://project.supabase.co",
                    "SUPABASE_SERVICE_KEY": "test-service-key",
                },
            ),
        ):
            with self.assertRaises(audio_store.SupabaseStorageUnavailable):
                audio_store.open_range("existing/track.mp3", 0, 1)

            key = (
                "https://project.supabase.co",
                "songs",
                "existing/track.mp3",
                3600,
            )
            with audio_store._signed_url_cache_lock:
                audio_store._signed_url_cache[key] = audio_store.SignedLease(
                    "https://project.supabase.co/storage/v1/object/sign/songs/x?token=old",
                    audio_store.time.monotonic() + 1800,
                )
            with self.assertRaises(audio_store.SupabaseStorageUnavailable):
                audio_store.create_signed_url("existing/track.mp3")
        self.assertEqual(requests, [])

    def test_upload_fails_before_quota_reservation_without_inline_fallback(self):
        audio_store.set_supabase_storage_available(False)
        with (
            patch.dict(
                os.environ,
                {
                    "VERVFY_STORAGE_WRITES_PAUSED": "0",
                    "VERVFY_STORAGE_BACKEND": "supabase",
                },
            ),
            patch.object(storage_lifecycle, "_reserve") as reserve,
        ):
            with self.assertRaises(audio_store.SupabaseStorageUnavailable):
                storage_lifecycle.upload_bytes("account-one", "audio", b"audio")
        reserve.assert_not_called()


if __name__ == "__main__":
    unittest.main()
