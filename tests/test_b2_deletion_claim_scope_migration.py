"""Static contract tests for the production-scoped 0059 B2 claim migration."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "alembic/versions/0059_b2_deletion_claim_scope.py"


def _assignments(source: str) -> dict[str, object]:
    tree = ast.parse(source)
    wanted = {
        "APPROVED_REQUESTS",
        "EXPECTED_UNPINNED_HELD",
        "EXPECTED_PINNED_HELD",
    }
    return {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in wanted
    }


class B2DeletionClaimScopeMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = MIGRATION.read_text(encoding="utf-8")
        cls.constants = _assignments(cls.source)
        start = cls.source.index(
            "CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items"
        )
        end = cls.source.index("\n    \"\"\")", start)
        cls.claim_sql = cls.source[start:end]

    def test_only_three_reviewed_accounts_are_in_scope(self):
        expected = {
            "9db0e131461940ec9d3fc22654e13346": (
                "35830c00-51ba-4ec7-8193-ad8b23b4600e", 81
            ),
            "e1e10fe3a5454774acfbc7d154ee1fb7": (
                "7cca1fd2-a00b-442a-8c99-6715130355c0", 7
            ),
            "eadfc3eb782a480c8c2365c73d5a2bda": (
                "7aeabf72-9f35-444f-88e1-76c2a59e73fd", 9
            ),
        }
        self.assertEqual(self.constants["APPROVED_REQUESTS"], expected)
        claim_owners = set(re.findall(r"'([0-9a-f]{32})'", self.claim_sql))
        self.assertEqual(claim_owners, set(expected))
        self.assertNotIn("b9bebd0b06e541d6889224e6e9fb88a6", self.claim_sql)
        self.assertNotIn("234a7b416110451f9152313f4a08a9b3", self.claim_sql)

    def test_all_ten_held_item_identities_are_pinned_to_preflight(self):
        self.assertEqual(
            self.constants["EXPECTED_UNPINNED_HELD"],
            {
                "49852728-9d59-423a-b783-4f5652ac77b0",
                "61e92ad9-f9af-4d0d-b6ae-96d141a9e7c5",
                "65196c13-259c-49ea-9096-67b0eb6650ad",
                "7ff05c3f-8145-4418-becc-973f57944b9b",
                "a45f18a2-cc75-43b8-91d9-df14e645f389",
            },
        )
        self.assertEqual(
            self.constants["EXPECTED_PINNED_HELD"],
            {
                "09c9630b-8fa3-46ed-8af9-ee17590a0c0b",
                "0bc3aed1-74c4-4fe3-b135-d86ba3e84686",
                "13543956-f748-4a9c-b470-b4ab6b157e06",
                "14003557-5ed3-4372-b7dc-d1120877a19d",
                "16134d48-ec43-49ea-9e35-0603213e0747",
            },
        )

    def test_migration_never_releases_held_items_or_marks_them_done(self):
        self.assertIn("status='held'", self.source)
        self.assertNotIn("SET status='pending'", self.source)
        self.assertNotIn("SET status='done'", self.source)
        self.assertNotIn("delete_object", self.source)
        self.assertNotIn("list_object_versions", self.source)
        self.assertIn("IF NOT gate_enabled", self.claim_sql)
        self.assertIn("i.source_state='ready'", self.claim_sql)
        self.assertIn("i.provider_version_id", self.source)

    def test_worker_boundary_and_forward_only_revision_are_preserved(self):
        self.assertIn('revision = "0059_b2_deletion_claim_scope"', self.source)
        self.assertIn(
            'down_revision = "0058_storage_cleanup_api_permissions"', self.source
        )
        self.assertIn("SET LOCAL ROLE vervfy_b2_deletion_owner", self.source)
        self.assertIn("RESET ROLE", self.source)
        self.assertIn("forward-only", self.source)


if __name__ == "__main__":
    unittest.main()
