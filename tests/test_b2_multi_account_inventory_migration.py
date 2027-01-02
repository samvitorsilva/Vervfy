"""Guards for the 0043 to 0044 B2 inventory migration."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from migration_snapshot import copy_migration_snapshot
from scripts import b2_multi_account_inventory_migration as runner
from storage_internal_acl import ACL_CHECK_REVISIONS


class B2MultiAccountInventoryMigrationTests(unittest.TestCase):
    def test_public_acl_checker_covers_both_target_revisions(self):
        self.assertTrue(
            {
                "0043_read_track_artwork_holds",
                "0044_b2_multi_account_inventory",
                "0045_recording_upload_recovery",
            }
            <= ACL_CHECK_REVISIONS
        )

    def test_artwork_acl_is_column_scoped(self):
        migration = (
            Path(runner.__file__).resolve().parents[1]
            / "alembic/versions/0043_read_track_artwork_holds.py"
        ).read_text()
        checker = (
            Path(runner.__file__).resolve().parent / "b2_held_artwork_migration.py"
        ).read_text()
        self.assertIn("GRANT SELECT(owner,track_id,object_id)", migration)
        self.assertIn("vervfy_b2.artwork_objects TO", migration)
        self.assertIn("has_column_privilege", checker)
        self.assertNotIn("has_table_privilege(current_user", checker)

    def test_exact_source_chain_and_writer_pause_gate(self):
        with self.assertRaisesRegex(
            runner.core.MigrationBlocked, "Local history must end at reviewed 0044"
        ):
            runner.validate_chain()
        with tempfile.TemporaryDirectory(
            prefix="vervfy-b2-inventory-history-test-"
        ) as directory:
            root = Path(directory)
            copy_migration_snapshot(
                runner.core.ROOT, root, "0062_b2_deletion_all_accounts"
            )
            with patch.object(runner.core, "ROOT", root):
                runner.validate_chain()
                with self.assertRaisesRegex(
                    runner.core.MigrationBlocked, "Pause writes"
                ):
                    runner.run(object(), operation="upgrade")


if __name__ == "__main__":
    unittest.main()
