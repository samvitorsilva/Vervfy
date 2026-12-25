"""Force RLS on the internal upload-job maintenance gate."""

import sqlalchemy as sa
from alembic import op

revision = "0056_upload_maintenance_gate_rls"
down_revision = "0055_listening_duration"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "ALTER TABLE vervfy_storage.upload_jobs_maintenance_gate "
        "ENABLE ROW LEVEL SECURITY"
    )
    op.execute(
        "ALTER TABLE vervfy_storage.upload_jobs_maintenance_gate "
        "FORCE ROW LEVEL SECURITY"
    )
    op.execute("""
        DROP POLICY IF EXISTS upload_jobs_maintenance_gate_owner
        ON vervfy_storage.upload_jobs_maintenance_gate
    """)
    op.execute(f"""
        CREATE POLICY upload_jobs_maintenance_gate_owner
        ON vervfy_storage.upload_jobs_maintenance_gate
        TO {OWNER}
        USING (true)
        WITH CHECK (true)
    """)
    op.execute("""
        REVOKE ALL PRIVILEGES
        ON TABLE vervfy_storage.upload_jobs_maintenance_gate
        FROM PUBLIC, app_runtime, storage_cleanup_worker
    """)
    # SECURITY DEFINER maintenance functions execute as this owner; no app or
    # worker role receives direct table access.
    op.execute(f"""
        GRANT SELECT, UPDATE
        ON TABLE vervfy_storage.upload_jobs_maintenance_gate
        TO {OWNER}
    """)


def downgrade():
    raise RuntimeError(
        "0056 is forward-only: removing RLS from the maintenance gate "
        "would weaken the upload-job maintenance boundary"
    )
