"""Block protected accounts from direct Supabase cleanup queueing."""

import sqlalchemy as sa
from alembic import op

revision = "0065_protect_maintainer_storage_queue"
down_revision = "0064_protect_owner_a_account_deletion"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
STORAGE_OWNER = "vervfy_storage_lifecycle_owner"
B2_OWNER = "vervfy_b2_deletion_owner"
APP_RUNTIME = "app_runtime"
B2_WORKER = "b2_deletion_worker"
PROTECTED_OWNER = "b9bebd0b06e541d6889224e6e9fb88a6"
OWNER_A = "9db0e131461940ec9d3fc22654e13346"
LOCK_SEED = 94855734117977


def _read_physical_gates(bind):
    bind.exec_driver_sql(f"SET LOCAL ROLE {STORAGE_OWNER}")
    storage_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one()
    bind.exec_driver_sql("RESET ROLE")
    bind.exec_driver_sql(f"SET LOCAL ROLE {B2_OWNER}")
    b2_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one()
    bind.exec_driver_sql("RESET ROLE")
    return storage_gate, b2_gate


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0065 requires PostgreSQL")
    identity = bind.execute(
        sa.text("SELECT session_user,current_user,current_database()")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0065 must run through the direct vervfy_prod_migrator login"
        )
    revision_rows = bind.execute(
        sa.text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision_rows != ["0064_protect_owner_a_account_deletion"]:
        raise RuntimeError("0065 requires the exact 0064 Alembic revision")
    for role in (STORAGE_OWNER, B2_OWNER):
        if not bind.execute(
            sa.text("SELECT pg_catalog.pg_has_role(current_user,:role,'SET')"),
            {"role": role},
        ).scalar_one():
            raise RuntimeError(f"0065 migration login cannot SET ROLE to {role}")
    if not bind.execute(sa.text("""
        SELECT pg_catalog.has_schema_privilege(
            :owner,'vervfy_storage','CREATE'
        )
    """), {"owner": STORAGE_OWNER}).scalar_one():
        raise RuntimeError(
            "0065 requires the DBA-provisioned temporary CREATE privilege "
            "for vervfy_storage_lifecycle_owner"
        )
    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0065 requires both physical deletion gates to remain closed")

    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_storage.queue_account_storage_cleanup(
            p_owner text
        ) RETURNS integer
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
                queued_count integer;
        BEGIN
            IF actor IS NULL OR p_owner IS DISTINCT FROM actor THEN
                RAISE EXCEPTION 'Account storage cleanup denied'
                    USING ERRCODE='42501';
            END IF;
            IF actor IN ('{PROTECTED_OWNER}','{OWNER_A}') THEN
                RAISE EXCEPTION 'Protected account cannot queue storage cleanup'
                    USING ERRCODE='42501';
            END IF;
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(actor,{LOCK_SEED})
            );
            INSERT INTO vervfy_storage.cleanup_jobs(
                object_id,requested_by,state
            )
            SELECT id,actor,
                   CASE WHEN classification='legacy'
                          OR state IN ('reserved','uploading','hold')
                        THEN 'held' ELSE 'pending' END
              FROM vervfy_storage.objects
             WHERE tenant_id=actor
            ON CONFLICT(object_id) DO NOTHING;
            GET DIAGNOSTICS queued_count=ROW_COUNT;
            RETURN queued_count;
        END
        $$
    """)
    op.execute("RESET ROLE")

    queue_state = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(
                   :runtime,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   :worker,p.oid,'EXECUTE'
               ),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                   ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
               ),
               pg_catalog.pg_get_functiondef(p.oid)
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_storage'
          AND p.proname='queue_account_storage_cleanup'
          AND pg_catalog.oidvectortypes(p.proargtypes)='text'
    """), {"runtime": APP_RUNTIME, "worker": B2_WORKER}).one_or_none()
    if queue_state is None or tuple(queue_state[:6]) != (
        STORAGE_OWNER, True, ["search_path=pg_catalog, pg_temp"],
        True, False, False,
    ):
        raise RuntimeError("0065 Supabase queue security postflight failed")
    queue_body = "".join(queue_state[6].split())
    protected_guard = (
        f"IFactorIN('{PROTECTED_OWNER}','{OWNER_A}')THEN"
    )
    if (
        protected_guard not in queue_body
        or queue_body.index(protected_guard)
        > queue_body.index("INSERTINTOvervfy_storage.cleanup_jobs")
    ):
        raise RuntimeError("0065 protected-account queue guard postflight failed")
    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0065 changed a physical deletion gate")


def downgrade():
    raise RuntimeError(
        "0065 is forward-only; protected-account queue guards must remain in force"
    )
