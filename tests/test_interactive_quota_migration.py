from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import interactive_quota_migration as launcher


class InteractiveQuotaLauncherTests(unittest.TestCase):
    def test_backup_hash_and_restore_confirmation_are_required(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "backup.dump"
            artifact.write_bytes(b"synthetic verified backup")
            digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
            with (
                patch.object(launcher, "_ask", side_effect=[str(artifact), digest, "RESTORE-VERIFIED"]),
            ):
                launcher._verify_backup()
            with (
                patch.object(launcher, "_ask", side_effect=[str(artifact), "0" * 64]),
                self.assertRaisesRegex(launcher.LauncherBlocked, "SHA-256 does not match"),
            ):
                launcher._verify_backup()

    def test_no_backup_requires_flag_and_exact_risk_acknowledgment(self):
        with patch.object(
            launcher, "_ask", side_effect=["PROCEED-WITHOUT-BACKUP"]
        ):
            launcher._verify_backup(acknowledge_no_backup=True)
        with (
            patch.object(launcher, "_ask", side_effect=["yes"]),
            self.assertRaisesRegex(
                launcher.LauncherBlocked, "No-backup risk was not acknowledged"
            ),
        ):
            launcher._verify_backup(acknowledge_no_backup=True)

    def test_no_backup_flag_does_not_skip_stopped_writer_or_other_gates(self):
        with (
            patch.object(launcher.sys.stdin, "isatty", return_value=True),
            patch.object(launcher, "_environment", return_value=({}, "url")),
            patch.object(launcher, "_verify_backup"),
            patch.object(launcher, "_ask", side_effect=["not-stopped"]),
            patch.object(launcher.runner, "run") as run,
        ):
            self.assertEqual(launcher.main(["--upgrade", "--acknowledge-no-backup"]), 1)
        run.assert_not_called()

    def test_connection_uses_hidden_prompt_and_validated_tls_target(self):
        with (
            patch.object(launcher, "_ask", side_effect=["direct", "/etc/ssl/certs/ca-certificates.crt"]),
            patch.object(launcher.getpass, "getpass", return_value="synthetic-secret") as prompt,
        ):
            env, url = launcher._environment()
        prompt.assert_called_once()
        self.assertIn("sslmode=verify-full", url)
        self.assertEqual(env["VERVFY_PRODUCTION_START_REVISION"], "0040_atomic_artwork_tombstones")
        self.assertNotIn("DATABASE_URL", env)
        self.assertNotIn("PGPASSWORD", env)
        # The URL is passed only to the guarded runner's child environment;
        # it must never be printed by the launcher or put in command arguments.
        self.assertEqual(prompt.call_args.args[0], "Migration password (hidden): ")

    def test_failed_backup_prevents_runner_invocation(self):
        with (
            patch.object(launcher.sys.stdin, "isatty", return_value=True),
            patch.object(launcher, "_environment", return_value=({}, "url")),
            patch.object(launcher, "_verify_backup", side_effect=launcher.LauncherBlocked("bad backup")),
            patch.object(launcher.runner, "run") as run,
        ):
            self.assertEqual(launcher.main(["--upgrade"]), 1)
        run.assert_not_called()

    def test_upgrade_requires_confirmations_then_runs_guarded_upgrade_and_postflight(self):
        target = type("Target", (), {"url": type("URL", (), {
            "render_as_string": lambda self, hide_password=False: "url"
        })()})()
        with (
            patch.object(launcher.sys.stdin, "isatty", return_value=True),
            patch.object(launcher, "_environment", return_value=({}, "url")),
            patch.object(launcher, "_verify_backup"),
            patch.object(launcher, "_ask", side_effect=["WRITERS-STOPPED", "LOCAL-0040-0041", "2030-01-01T00:00:00Z"]),
            patch.object(launcher.runner.core, "load_target", return_value=target),
            patch.object(launcher.runner, "validate_chain"),
            patch.object(launcher.runner, "run") as run,
            patch.object(launcher, "_verify_postflight") as postflight,
        ):
            self.assertEqual(launcher.main(["--upgrade"]), 0)
        run.assert_called_once_with(target, upgrade=True, expires_at="2030-01-01T00:00:00Z", writers_stopped=True)
        postflight.assert_called_once_with({}, "url")


if __name__ == "__main__":
    unittest.main()
