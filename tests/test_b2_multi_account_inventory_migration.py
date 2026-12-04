"""Guards for the 0043 to 0044 B2 inventory migration."""

import unittest

from scripts import b2_multi_account_inventory_migration as runner


class B2MultiAccountInventoryMigrationTests(unittest.TestCase):
    def test_exact_source_chain_and_writer_pause_gate(self):
        runner.validate_chain()
        with self.assertRaisesRegex(runner.core.MigrationBlocked, "Pause writes"):
            runner.run(object(), operation="upgrade")


if __name__ == "__main__":
    unittest.main()
