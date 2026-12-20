
"""Restrict tenant-scoped upload-job routines to app_runtime."""

import sqlalchemy as sa

from alembic import op
from scripts.upload_job_security import (
    UPLOAD_JOB_PROCESSING_SIGNATURES,
    UPLOAD_JOB_WRITER_LOCK_ID,
    verify_upload_job_processing_acl,
    verify_upload_job_role_memberships,
    verify_upload_job_writer_gate,
)

revision = "0053_upload_job_worker"
down_revision = "0052_upload_job_access"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
WORKER = "storage_cleanup_worker"
APP_RUNTIME = "app_runtime"
CLEANUP = "vervfy_storage_cleanup"

WORKER_FUNCTIONS = UPLOAD_JOB_PROCESSING_SIGNATURES


def _install_upload_jobs_writer_gate(bind):
    quote = bind.dialect.identifier_preparer.quote
    migration_role = bind.execute(sa.text("SELECT current_user")).scalar_one()
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_storage TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE TABLE vervfy_storage.upload_jobs_maintenance_gate (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            active boolean NOT NULL
        )
    """)
    op.execute("""
        INSERT INTO vervfy_storage.upload_jobs_maintenance_gate(singleton,active)
        VALUES (true,true)
    """)
    op.execute(f"""
        CREATE FUNCTION vervfy_storage.assert_upload_jobs_available()
        RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF NOT pg_catalog.pg_try_advisory_xact_lock_shared(
                {UPLOAD_JOB_WRITER_LOCK_ID}::bigint
            ) THEN
                RAISE EXCEPTION 'Upload jobs are under maintenance'
                    USING ERRCODE='55P03';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM vervfy_storage.upload_jobs_maintenance_gate
                WHERE singleton AND active
            ) THEN
                RAISE EXCEPTION 'Upload jobs are under maintenance'
                    USING ERRCODE='55P03';
            END IF;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.set_upload_jobs_maintenance(
            p_active boolean
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF p_active IS NULL THEN
                RAISE EXCEPTION 'Invalid upload-job maintenance state'
                    USING ERRCODE='22023';
            END IF;
            UPDATE vervfy_storage.upload_jobs_maintenance_gate
            SET active=p_active WHERE singleton;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Upload-job maintenance gate is missing'
                    USING ERRCODE='55000';
            END IF;
        END
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION vervfy_storage.guard_upload_jobs_write()
        RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            PERFORM vervfy_storage.assert_upload_jobs_available();
            IF TG_OP='DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
            vervfy_storage.assert_upload_jobs_available() FROM PUBLIC
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
            vervfy_storage.set_upload_jobs_maintenance(boolean) FROM PUBLIC
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
            vervfy_storage.guard_upload_jobs_write() FROM PUBLIC
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION
            vervfy_storage.assert_upload_jobs_available()
            TO app_runtime,storage_cleanup_worker
    """)
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "vervfy_storage.guard_upload_jobs_write() TO "
        + quote(migration_role)
    )
    op.execute("RESET ROLE")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_storage FROM " + OWNER)
    op.execute("""
        CREATE TRIGGER upload_jobs_maintenance_gate
        BEFORE INSERT OR UPDATE OR DELETE ON public.upload_jobs
        FOR EACH ROW EXECUTE FUNCTION vervfy_storage.guard_upload_jobs_write()
    """)
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION "
        "vervfy_storage.guard_upload_jobs_write() FROM "
        + quote(migration_role)
    )
    op.execute("RESET ROLE")


def _remove_processing_function_access(bind):
    quote = bind.dialect.identifier_preparer.quote
    grants = bind.execute(
        sa.text("""
            SELECT DISTINCT role.rolname
            FROM unnest(CAST(:signatures AS regprocedure[]))
                 AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function ON function.oid=wanted.signature
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    function.proacl,
                    pg_catalog.acldefault('f'::"char",function.proowner)
                )
            ) AS acl
            JOIN pg_catalog.pg_roles AS role ON role.oid=acl.grantee
            WHERE role.rolname NOT IN (:owner,:runtime)
        """),
        {
            "owner": OWNER,
            "runtime": APP_RUNTIME,
            "signatures": list(WORKER_FUNCTIONS),
        },
    ).scalars().all()
    op.execute(f"SET LOCAL ROLE {OWNER}")
    for signature in WORKER_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC CASCADE")
        for role in grants:
            op.execute(
                f"REVOKE ALL ON FUNCTION {signature} "
                f"FROM {quote(role)} CASCADE"
            )
        op.execute(
            f"REVOKE ALL PRIVILEGES ON FUNCTION {signature} "
            f"FROM {APP_RUNTIME} CASCADE"
        )
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_RUNTIME}")
    op.execute("RESET ROLE")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Confirm the exact 0052 routines exist and retain their security boundary.
    routines = bind.execute(
        sa.text("""
            SELECT signature::regprocedure::text AS signature,
                   pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                   function.prosecdef AS security_definer
            FROM unnest(CAST(:signatures AS regprocedure[]))
                 AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function
              ON function.oid = signature
        """),
        {"signatures": list(WORKER_FUNCTIONS)},
    ).mappings().all()

    if (
        len(routines) != len(WORKER_FUNCTIONS)
        or any(
            row["owner"] != OWNER or not row["security_definer"]
            for row in routines
        )
    ):
        raise RuntimeError(
            "0053 requires all six 0052 worker routines to exist "
            "as SECURITY DEFINER functions owned by the lifecycle owner"
        )

    _install_upload_jobs_writer_gate(bind)
    _remove_processing_function_access(bind)

    op.execute(f"SET LOCAL ROLE {OWNER}")
    verify_upload_job_processing_acl(bind, worker_execute=False)
    verify_upload_job_role_memberships(bind)
    verify_upload_job_writer_gate(bind, maintenance_active=True)
    op.execute("RESET ROLE")

    direct_access = bind.execute(
        sa.text("""
            SELECT
                pg_catalog.has_table_privilege(
                    'app_runtime', 'public.upload_jobs',
                    'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                )
                OR pg_catalog.has_any_column_privilege(
                    'app_runtime', 'public.upload_jobs',
                    'SELECT,INSERT,UPDATE,REFERENCES'
                ) AS runtime_access,
                pg_catalog.has_table_privilege(
                    'storage_cleanup_worker', 'public.upload_jobs',
                    'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                )
                OR pg_catalog.has_any_column_privilege(
                    'storage_cleanup_worker', 'public.upload_jobs',
                    'SELECT,INSERT,UPDATE,REFERENCES'
                ) AS worker_access
        """)
    ).one()

    if direct_access.runtime_access or direct_access.worker_access:
        raise RuntimeError(
            "0053 detected direct upload_jobs table or column privileges"
        )


def downgrade():
    raise RuntimeError(
        "0053 is forward-only; do not restore worker access to "
        "tenant-scoped upload-job routines"
    )
