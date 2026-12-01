from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import interactive_b2_migration as interactive


class InteractiveB2MigrationTests(unittest.TestCase):
    def test_health_and_exact_paused_response_are_required(self):
        health = unittest.mock.MagicMock()
        health.__enter__.return_value.status = 200
        health.__enter__.return_value.read.return_value = b"ok"
        paused = HTTPError(
            interactive.PRODUCTION_API_ORIGIN + "/api/tracks/__writer_pause_probe__/cover",
            503,
            "paused",
            {},
            io.BytesIO(json.dumps({
                "detail": "Storage changes are temporarily paused"
            }).encode()),
        )
        with patch.object(interactive, "urlopen", side_effect=[health, paused]) as open_url:
            interactive._verify_service_health_and_writer_pause()
        self.assertEqual(open_url.call_count, 2)
        self.assertEqual(open_url.call_args_list[0].args[0].full_url,
                         interactive.PRODUCTION_API_ORIGIN + "/healthz")
        self.assertEqual(open_url.call_args_list[1].args[0].method, "DELETE")

    def test_probe_stops_when_write_pause_is_not_confirmed(self):
        health = unittest.mock.MagicMock()
        health.__enter__.return_value.status = 200
        health.__enter__.return_value.read.return_value = b"ok"
        with (
            patch.object(interactive, "urlopen", side_effect=[health, OSError("not paused")]),
            self.assertRaisesRegex(RuntimeError, "write-pause probe failed"),
        ):
            interactive._verify_service_health_and_writer_pause()

    def test_main_runs_read_only_check_and_never_upgrade(self):
        with (
            patch("builtins.input", return_value="MIGRATE-PRODUCTION"),
            patch.object(interactive, "_environment", return_value={"TEST": "1"}),
            patch.object(interactive, "_verify_service_health_and_writer_pause"),
            patch.object(interactive, "_run_read_only_preflight", return_value=0) as run,
        ):
            self.assertEqual(interactive.main(), 0)
        run.assert_called_once_with({"TEST": "1"})


if __name__ == "__main__":
    unittest.main()
