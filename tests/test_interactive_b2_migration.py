from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import interactive_b2_migration as interactive


class InteractiveB2MigrationTests(unittest.TestCase):
    def test_quota_flag_dispatches_to_0041_launcher(self):
        with patch("scripts.interactive_quota_migration.main", return_value=7) as quota:
            self.assertEqual(interactive.main(["--quota-0041", "--upgrade"]), 7)
        quota.assert_called_once_with(["--upgrade"])

    def test_quota_0042_dispatches_guarded_check_upgrade_and_postflight(self):
        for args, expected in (([], ["--transfer-0042"]),
                               (["--upgrade"], ["--upgrade", "--transfer-0042"]),
                               (["--postflight"], ["--transfer-0042", "--postflight"])):
            with self.subTest(args=args), patch(
                "scripts.interactive_quota_migration.main", return_value=9
            ) as quota:
                self.assertEqual(interactive.main(["--quota-0042", *args]), 9)
            quota.assert_called_once_with(expected)

    def test_held_artwork_0043_dispatches_guarded_check_upgrade_and_postflight(self):
        for args, expected in (([], ["--held-artwork-0043"]),
                               (["--upgrade"], ["--upgrade", "--held-artwork-0043"]),
                               (["--postflight"], ["--held-artwork-0043", "--postflight"])):
            with self.subTest(args=args), patch(
                "scripts.interactive_quota_migration.main", return_value=9
            ) as quota:
                self.assertEqual(
                    interactive.main(["--held-artwork-0043", *args]), 9
                )
            quota.assert_called_once_with(expected)

    def test_multi_account_inventory_0044_dispatches_guarded_operations(self):
        for args, expected in (
            ([], ["--multi-account-inventory-0044"]),
            (["--upgrade"], ["--upgrade", "--multi-account-inventory-0044"]),
            (["--postflight"], ["--multi-account-inventory-0044", "--postflight"]),
        ):
            with self.subTest(args=args), patch(
                "scripts.interactive_quota_migration.main", return_value=9
            ) as quota:
                self.assertEqual(
                    interactive.main(["--multi-account-inventory-0044", *args]), 9
                )
            quota.assert_called_once_with(expected)

    def test_no_backup_flag_is_forwarded_for_check_and_upgrade(self):
        for upgrade in ([], ["--upgrade"]):
            with self.subTest(upgrade=upgrade), patch(
                "scripts.interactive_quota_migration.main", return_value=7
            ) as quota:
                self.assertEqual(interactive.main(
                    ["--quota-0041", *upgrade, "--acknowledge-no-backup"]
                ), 7)
                quota.assert_called_once_with([*upgrade, "--acknowledge-no-backup"])

    def test_no_backup_flag_requires_quota_mode_before_any_access(self):
        for mode in ([], ["--rollout"]):
            with (
                self.subTest(mode=mode),
                patch.object(interactive, "_environment") as environment,
                self.assertRaises(SystemExit) as stopped,
            ):
                interactive.main([*mode, "--acknowledge-no-backup"])
            self.assertEqual(stopped.exception.code, 2)
            environment.assert_not_called()

    def test_no_backup_dispatch_requires_exact_acknowledgment_and_writer_gate(self):
        from scripts import interactive_quota_migration as quota

        for responses, expected_prompts in (
            (["yes"], 1),
            (["PROCEED-WITHOUT-BACKUP", "not-stopped"], 2),
        ):
            with (
                self.subTest(responses=responses),
                patch.object(quota.sys.stdin, "isatty", return_value=True),
                patch.object(quota, "_environment", return_value=({}, "url")),
                patch.object(quota, "_ask", side_effect=responses) as ask,
                patch.object(quota.runner.core, "load_target") as load_target,
                patch.object(quota.runner, "run") as run,
            ):
                self.assertEqual(interactive.main([
                    "--quota-0041", "--upgrade", "--acknowledge-no-backup"
                ]), 1)
            self.assertEqual(ask.call_count, expected_prompts)
            self.assertIn("PROCEED-WITHOUT-BACKUP", ask.call_args_list[0].args[0])
            load_target.assert_not_called()
            run.assert_not_called()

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
