from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "alembic/versions/0061_b2_deletion_held_item_replay.py"


class B2DeletionHeldItemReplayMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = MIGRATION.read_text(encoding="utf-8")

    def test_revision_follows_0060(self):
        self.assertIn('revision = "0061_b2_deletion_held_item_replay"', self.source)
        self.assertIn(
            'down_revision = "0060_b2_deletion_item_scoped_claims"',
            self.source,
        )

    def test_replay_requires_exact_item_and_locked_eligible_state(self):
        self.assertIn("p_request_id uuid", self.source)
        self.assertIn("p_object_id uuid", self.source)
        self.assertIn("FOR UPDATE", self.source)
        for predicate in (
            "v_source_state IS DISTINCT FROM 'ready'",
            "v_status IS DISTINCT FROM 'held'",
            "v_failure_code IS DISTINCT FROM 'manual_review'",
            "v_object_key IS DISTINCT FROM 'media/' || p_object_id::text",
            "v_attempt_count >= 100",
        ):
            with self.subTest(predicate=predicate):
                self.assertIn(predicate, self.source)

    def test_replay_preserves_object_identity_and_attempt_history(self):
        function_body = self.source.split("CREATE FUNCTION", 1)[1].split(
            "$b2$", 1
        )[1]
        update_body = function_body.split("UPDATE vervfy_b2.account_deletion_items", 1)[1]
        update_body = update_body.split("WHERE request_id=p_request_id", 1)[0]
        self.assertIn("status='retry'", update_body)
        self.assertIn("failure_code=NULL", update_body)
        self.assertNotIn("object_key=", update_body)
        self.assertNotIn("provider_version_id=", update_body)
        self.assertNotIn("attempt_count=", update_body)

    def test_function_is_migration_only_and_not_granted_to_workers(self):
        self.assertIn("session_user <> 'vervfy_prod_migrator'", self.source)
        self.assertIn("FROM PUBLIC", self.source)
        self.assertIn("TO vervfy_prod_migrator", self.source)
        self.assertIn("FROM b2_deletion_worker,app_runtime", self.source)
        self.assertIn("acl.grantee=0 AND acl.privilege_type='EXECUTE'", self.source)

    def test_migration_does_not_change_gate_or_release_items_automatically(self):
        self.assertNotIn("account_deletion_gate", self.source)
        self.assertNotIn("UPDATE vervfy_b2.account_deletion_items", self.source.split(
            "CREATE FUNCTION", 1
        )[0])


if __name__ == "__main__":
    unittest.main()
