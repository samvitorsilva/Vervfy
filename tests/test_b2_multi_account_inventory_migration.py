"""Guards for the 0043 to 0044 B2 inventory migration."""

import unittest
from pathlib import Path

from scripts import b2_multi_account_inventory_migration as runner


class B2MultiAccountInventoryMigrationTests(unittest.TestCase):
    def test_artwork_acl_is_column_scoped(self):
        migration = (
            Path(runner.__file__).resolve().parents[1]
            / "alembic/versions/0043_read_track_artwork_holds.py"
        ).read_text()
        checker = Path(runner.__file__).read_text()
        self.assertIn(
            "GRANT SELECT(owner,track_id,object_id) ON vervfy_b2.artwork_objects",
            migration,
        )
        self.assertIn("has_column_privilege", checker)
        self.assertNotIn("has_table_privilege(current_user", checker)

    def test_exact_source_chain_and_writer_pause_gate(self):
        runner.validate_chain()
        with self.assertRaisesRegex(runner.core.MigrationBlocked, "Pause writes"):
            runner.run(object(), operation="upgrade")


if __name__ == "__main__":
    unittest.main()
