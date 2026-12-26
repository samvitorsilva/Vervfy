"""PostgreSQL regression for account deletion and upload-job FK cascade."""

import unittest

import sqlalchemy as sa

from tests.test_staging_migrations import StagingPostgresTests


class TestAccountDeletionUploadJobCascadePostgres(unittest.TestCase):
    migration_target = "head"
    account_snapshot = staticmethod(StagingPostgresTests.account_snapshot)

    @classmethod
    def setUpClass(cls):
        StagingPostgresTests.setUpClass.__func__(cls)
        cls.runtime_engine = sa.create_engine(
            cls.engine.url.set(username="app_runtime")
        )
        cls.addClassCleanup(cls.runtime_engine.dispose)

    def test_app_runtime_can_delete_user_without_direct_upload_jobs_delete(self):
        user_id = "cascade-user"
        job_id = "cascade-job"

        with self.engine.begin() as connection:
            connection.execute(
                sa.text("""
                    INSERT INTO public.users(
                        id, username, username_key, password_hash, created_at
                    ) VALUES (:id, :username, :username, 'test-hash', 1)
                """),
                {"id": user_id, "username": "cascade-user"},
            )
            connection.execute(
                sa.text("""
                    INSERT INTO public.upload_jobs(
                        id, user_id, filename, storage_path, created_at, status
                    ) VALUES (:job, :user, 'cascade.mp3',
                              'cascade/test.mp3', 1, 'pending')
                """),
                {"job": job_id, "user": user_id},
            )

        with self.runtime_engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL ROLE app_runtime")
            connection.execute(
                sa.text(
                    "SELECT pg_catalog.set_config("
                    "'app.current_user_id', :user_id, true)"
                ),
                {"user_id": user_id},
            )
            self.assertFalse(
                connection.execute(
                    sa.text("""
                        SELECT pg_catalog.has_table_privilege(
                            current_user, 'public.upload_jobs', 'DELETE'
                        )
                    """)
                ).scalar_one()
            )
            deleted = connection.execute(
                sa.text("DELETE FROM public.users WHERE id=:user_id"),
                {"user_id": user_id},
            )
            self.assertEqual(deleted.rowcount, 1)

        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(
                    sa.text("SELECT count(*) FROM public.users WHERE id=:id"),
                    {"id": user_id},
                ).scalar_one(),
                0,
            )
            self.assertEqual(
                connection.execute(
                    sa.text("SELECT count(*) FROM public.upload_jobs WHERE id=:id"),
                    {"id": job_id},
                ).scalar_one(),
                0,
            )
