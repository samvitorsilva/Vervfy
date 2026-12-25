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

    # The table is owned by the lifecycle role, not the migration login.
    # Perform DDL as that exact owner; this is the same guarded role boundary
    # used when the table and its SECURITY DEFINER routines were created.
    op.execute("SET LOCAL ROLE " + OWNER)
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
        FROM PUBLIC
    """)
    op.execute("""
        DO $
        DECLARE grantee_name name;
        BEGIN
            FOR grantee_name IN
                SELECT DISTINCT role.rolname
                FROM pg_catalog.pg_class AS relation
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(
                        relation.relacl,
                        pg_catalog.acldefault('r'::"char", relation.relowner)
                    )
                ) AS acl
                JOIN pg_catalog.pg_roles AS role ON role.oid=acl.grantee
                WHERE relation.oid =
                    'vervfy_storage.upload_jobs_maintenance_gate'::regclass
                  AND acl.grantee <> relation.relowner
            LOOP
                EXECUTE pg_catalog.format(
                    'REVOKE ALL PRIVILEGES ON TABLE '
                    'vervfy_storage.upload_jobs_maintenance_gate FROM %I',
                    grantee_name
                );
            END LOOP;
        END
        $
    """)
    # The table owner already has implicit table privileges; do not add an
    # explicit ACL entry. SECURITY DEFINER functions execute as this owner.
    op.execute("RESET ROLE")


def downgrade():
    raise RuntimeError(
        "0056 is forward-only: removing RLS from the maintenance gate "
        "would weaken the upload-job maintenance boundary"
    )
