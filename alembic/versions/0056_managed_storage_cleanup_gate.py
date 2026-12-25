"""Add a separately gated, least-privilege managed Storage cleanup capability."""

import re

import sqlalchemy as sa
from alembic import op

revision = "0056_managed_storage_cleanup_gate"
down_revision = "0055_listening_duration"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
WORKER = "storage_cleanup_worker"
APP_RUNTIME = "app_runtime"
CLEANUP = "vervfy_storage_cleanup"
MIGRATOR = "vervfy_prod_migrator"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0056 requires PostgreSQL")
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0056 requires the public application schema")

    roles = set(
        bind.execute(
            sa.text("""
                SELECT rolname FROM pg_catalog.pg_roles
                WHERE rolname IN (:owner,:worker,:runtime,:cleanup,:migrator)
            """),
            {
                "owner": OWNER,
                "worker": WORKER,
                "runtime": APP_RUNTIME,
                "cleanup": CLEANUP,
                "migrator": MIGRATOR,
            },
        ).scalars()
    )
    if roles != {OWNER, WORKER, APP_RUNTIME, CLEANUP, MIGRATOR}:
        raise RuntimeError("0056 requires the reviewed cleanup and migration roles")
    if not bind.execute(
        sa.text("SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')"),
        {"owner": OWNER},
    ).scalar_one():
        raise RuntimeError("0056 migration login cannot SET ROLE to lifecycle owner")

    function_owner = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_userbyid(p.proowner)
            FROM pg_catalog.pg_proc p
            WHERE p.oid=pg_catalog.to_regprocedure(
                'vervfy_storage.claim_next_cleanup()'
            )
        """)
    ).scalar_one_or_none()
    if function_owner != OWNER:
        raise RuntimeError("0056 cleanup claim function has an unexpected owner")

    # The old immutable namespace flag remains false. A separate gate avoids
    # mutating the immutable namespace binding and starts closed by construction.
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_storage TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE TABLE vervfy_storage.cleanup_gate (
            singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
            enabled boolean NOT NULL DEFAULT false
        )
    """)
    op.execute(
        "INSERT INTO vervfy_storage.cleanup_gate(singleton,enabled) VALUES(true,false)"
    )
    op.execute("ALTER TABLE vervfy_storage.cleanup_gate ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vervfy_storage.cleanup_gate FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY cleanup_gate_owner
        ON vervfy_storage.cleanup_gate
        TO vervfy_storage_lifecycle_owner
        USING(true) WITH CHECK(true)
    """)
    op.execute(
        "GRANT SELECT,UPDATE ON vervfy_storage.cleanup_gate "
        "TO vervfy_storage_lifecycle_owner"
    )

    op.execute("""
        CREATE FUNCTION vervfy_storage.cleanup_gate_is_open()
        RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp
        AS $$
            SELECT coalesce(
                (SELECT enabled FROM vervfy_storage.cleanup_gate
                 WHERE singleton),
                false
            )
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.cleanup_enabled(
            p_id uuid,p_environment text,p_endpoint text,p_bucket text
        ) RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF session_user<>'storage_cleanup_worker' THEN
                RAISE EXCEPTION 'Cleanup status requires the dedicated worker role'
                    USING ERRCODE='42501';
            END IF;
            IF NOT EXISTS(
                SELECT 1 FROM vervfy_storage.namespaces
                WHERE id=1 AND namespace_id=p_id AND environment=p_environment
                  AND endpoint=p_endpoint AND bucket=p_bucket
            ) THEN
                RAISE EXCEPTION 'Storage namespace binding mismatch'
                    USING ERRCODE='55000';
            END IF;
            RETURN vervfy_storage.cleanup_gate_is_open();
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.set_cleanup_enabled(p_enabled boolean)
        RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF session_user<>'vervfy_prod_migrator' OR p_enabled IS NULL THEN
                RAISE EXCEPTION 'Cleanup activation requires explicit migration authorization'
                    USING ERRCODE='42501';
            END IF;
            UPDATE vervfy_storage.cleanup_gate
            SET enabled=p_enabled WHERE singleton;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Cleanup gate is missing' USING ERRCODE='55000';
            END IF;
            RETURN p_enabled;
        END
        $$
    """)

    # Preserve the fully reviewed 0031 claim implementation and add two
    # fail-closed checks: only the dedicated worker may claim, and the separate
    # activation gate must be open. Abort if the upstream function shape changed.
    definition = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_functiondef(
                'vervfy_storage.claim_next_cleanup()'::regprocedure
            )
        """)
    ).scalar_one()
    pattern = re.compile(r"(\bBEGIN\s*\n)([ \t]*)(FOR candidate IN)")
    replacement = (
        r"\1\2IF session_user<>'storage_cleanup_worker' THEN "
        "RAISE EXCEPTION 'Cleanup claims require the dedicated worker role' "
        "USING ERRCODE='42501'; END IF;\n"
        r"\2IF NOT vervfy_storage.cleanup_gate_is_open() THEN RETURN; END IF;\n"
        r"\2\3"
    )
    guarded_definition, replacements = pattern.subn(replacement, definition, count=1)
    if replacements != 1:
        raise RuntimeError("0056 could not safely identify the reviewed claim function")
    op.execute(guarded_definition)

    for signature in (
        "vervfy_storage.cleanup_gate_is_open()",
        "vervfy_storage.cleanup_enabled(uuid,text,text,text)",
        "vervfy_storage.set_cleanup_enabled(boolean)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")

    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_storage.cleanup_gate_is_open() "
        "TO vervfy_prod_migrator"
    )
    op.execute(
        "GRANT USAGE ON SCHEMA vervfy_storage TO storage_cleanup_worker"
    )
    op.execute("""
        GRANT EXECUTE ON FUNCTION
            vervfy_storage.cleanup_enabled(uuid,text,text,text)
        TO storage_cleanup_worker
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION
            vervfy_storage.set_cleanup_enabled(boolean)
        TO vervfy_prod_migrator
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION vervfy_storage.claim_next_cleanup()
        FROM PUBLIC,app_runtime,vervfy_storage_cleanup,storage_cleanup_worker
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION vervfy_storage.claim_next_cleanup()
        TO storage_cleanup_worker
    """)

    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_storage FROM {OWNER}")

    access = bind.execute(sa.text("""
        SELECT
            has_function_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.claim_next_cleanup()','EXECUTE'
            ) AS worker_claim,
            has_function_privilege(
                'app_runtime',
                'vervfy_storage.claim_next_cleanup()','EXECUTE'
            ) AS runtime_claim,
            has_function_privilege(
                'vervfy_storage_cleanup',
                'vervfy_storage.claim_next_cleanup()','EXECUTE'
            ) AS cleanup_claim,
            has_function_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.cleanup_enabled(uuid,text,text,text)','EXECUTE'
            ) AS worker_status,
            has_function_privilege(
                'app_runtime',
                'vervfy_storage.cleanup_enabled(uuid,text,text,text)','EXECUTE'
            ) AS runtime_status,
            has_function_privilege(
                'vervfy_prod_migrator',
                'vervfy_storage.set_cleanup_enabled(boolean)','EXECUTE'
            ) AS migrator_activation,
            has_function_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.set_cleanup_enabled(boolean)','EXECUTE'
            ) AS worker_activation,
            has_function_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.complete_cleanup(uuid,uuid)','EXECUTE'
            ) AS worker_complete,
            has_function_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.retry_cleanup(uuid,uuid,text)','EXECUTE'
            ) AS worker_retry
    """)).one()
    if (
        not access.worker_claim
        or access.runtime_claim
        or access.cleanup_claim
        or not access.worker_status
        or access.runtime_status
        or not access.migrator_activation
        or access.worker_activation
        or not access.worker_complete
        or not access.worker_retry
    ):
        raise RuntimeError("0056 cleanup function privileges are not least-privilege")
    if bind.execute(
        sa.text("SELECT vervfy_storage.cleanup_gate_is_open()")
    ).scalar_one():
        raise RuntimeError("0056 cleanup activation gate must remain closed")


def downgrade():
    raise RuntimeError(
        "0056 is forward-only: cleanup claims and activation require reviewed recovery"
    )
