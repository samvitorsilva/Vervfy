"""Prevent Owner A account deletion and storage cleanup queueing."""

import sqlalchemy as sa
from alembic import op

revision = "0064_protect_owner_a_account_deletion"
down_revision = "0063_upload_finalization_deletion_lock"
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
        raise RuntimeError("0064 requires PostgreSQL")
    identity = bind.execute(
        sa.text("SELECT session_user,current_user,current_database()")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0064 must run through the direct vervfy_prod_migrator login"
        )
    revision_rows = bind.execute(
        sa.text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision_rows != ["0063_upload_finalization_deletion_lock"]:
        raise RuntimeError("0064 requires the exact 0063 Alembic revision")

    for role in (STORAGE_OWNER, B2_OWNER):
        if not bind.execute(
            sa.text("SELECT pg_catalog.pg_has_role(current_user,:role,'SET')"),
            {"role": role},
        ).scalar_one():
            raise RuntimeError(f"0064 migration login cannot SET ROLE to {role}")

    if not bind.execute(sa.text("""
        SELECT pg_catalog.has_schema_privilege(
            :owner,'vervfy_storage','CREATE'
        )
    """), {"owner": STORAGE_OWNER}).scalar_one():
        raise RuntimeError(
            "0064 requires the DBA-provisioned temporary CREATE privilege "
            "for vervfy_storage_lifecycle_owner"
        )
    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0064 requires both physical deletion gates to remain closed")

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
            IF actor='{OWNER_A}' THEN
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

    # The migration login owns vervfy_b2. CREATE is limited to this migration.
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {B2_OWNER}")
    op.execute(f"SET LOCAL ROLE {B2_OWNER}")
    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.enqueue_account_deletion()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE deletion_request_id uuid;
        BEGIN
            IF OLD.id='{OWNER_A}' THEN
                RAISE EXCEPTION 'Protected account cannot be deleted'
                    USING ERRCODE='42501';
            END IF;
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(OLD.id,{LOCK_SEED})
            );
            IF NOT EXISTS(
                SELECT 1 FROM vervfy_b2.objects WHERE owner=OLD.id
            ) THEN
                RETURN OLD;
            END IF;

            IF EXISTS(
                SELECT 1 FROM vervfy_b2.track_objects t
                WHERE t.owner=OLD.id AND NOT EXISTS(
                    SELECT 1 FROM vervfy_b2.objects o
                    WHERE o.owner=t.owner AND o.id=t.object_id
                )
            ) OR EXISTS(
                SELECT 1 FROM vervfy_b2.artwork_objects a
                WHERE a.owner=OLD.id AND a.object_id IS NOT NULL
                  AND NOT EXISTS(
                    SELECT 1 FROM vervfy_b2.objects o
                    WHERE o.owner=a.owner AND o.id=a.object_id
                  )
            ) THEN
                RAISE EXCEPTION 'B2 account ledger references are inconsistent'
                    USING ERRCODE='55000';
            END IF;

            INSERT INTO vervfy_b2.account_deletion_requests(owner)
            VALUES(OLD.id)
            ON CONFLICT(owner) DO NOTHING
            RETURNING id INTO deletion_request_id;
            IF deletion_request_id IS NULL THEN
                SELECT id INTO STRICT deletion_request_id
                FROM vervfy_b2.account_deletion_requests WHERE owner=OLD.id;
            END IF;

            INSERT INTO vervfy_b2.account_deletion_items(
                request_id,object_id,object_key,provider_version_id,size,digest,
                content_type,source_state,status
            )
            SELECT deletion_request_id,o.id,'media/'||o.id::text,o.version,o.size,o.digest,
                   o.content_type,o.state,
                   CASE WHEN o.state='ready' THEN 'pending' ELSE 'held' END
            FROM vervfy_b2.objects o
            WHERE o.owner=OLD.id
            ON CONFLICT(request_id,object_id) DO NOTHING;

            PERFORM vervfy_b2.refresh_account_deletion_request(deletion_request_id);
            RETURN OLD;
        END
        $$
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.protect_maintainer_account()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            IF OLD.id IN ('{PROTECTED_OWNER}','{OWNER_A}') THEN
                RAISE EXCEPTION 'Protected Vervfy account cannot be deleted'
                    USING ERRCODE='42501';
            END IF;
            RETURN OLD;
        END
        $b2$
    """)
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {B2_OWNER}")
    op.execute("RESET ROLE")

    queue_state = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(:runtime,p.oid,'EXECUTE'),
               pg_catalog.has_function_privilege(:worker,p.oid,'EXECUTE'),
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
        raise RuntimeError("0064 Supabase queue security postflight failed")
    queue_body = "".join(queue_state[6].split())
    if (
        f"IFactor='{OWNER_A}'THEN" not in queue_body
        or queue_body.index(f"IFactor='{OWNER_A}'THEN")
        > queue_body.index("INSERTINTOvervfy_storage.cleanup_jobs")
    ):
        raise RuntimeError("0064 Supabase Owner A queue guard postflight failed")

    b2_states = bind.execute(sa.text("""
        SELECT p.proname,pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,
               p.proconfig,pg_catalog.pg_get_functiondef(p.oid)
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2'
          AND p.proname IN (
              'enqueue_account_deletion','protect_maintainer_account'
          )
    """)).mappings().all()
    definitions = {row["proname"]: "".join(row["pg_get_functiondef"].split())
                   for row in b2_states}
    if len(definitions) != 2 or any(
        row["pg_get_userbyid"] != B2_OWNER
        or not row["prosecdef"]
        or tuple(row["proconfig"] or ()) != ("search_path=pg_catalog, pg_temp",)
        for row in b2_states
    ):
        raise RuntimeError("0064 B2 deletion guard security postflight failed")
    enqueue_body = definitions["enqueue_account_deletion"]
    protect_body = definitions["protect_maintainer_account"]
    if (
        f"IFOLD.id='{OWNER_A}'THEN" not in enqueue_body
        or enqueue_body.index(f"IFOLD.id='{OWNER_A}'THEN")
        > enqueue_body.index("INSERTINTOvervfy_b2.account_deletion_requests")
        or f"IFOLD.idIN('{PROTECTED_OWNER}','{OWNER_A}')" not in protect_body
    ):
        raise RuntimeError("0064 B2 Owner A delete guard postflight failed")

    triggers = bind.execute(sa.text("""
        SELECT
          EXISTS (
              SELECT 1 FROM pg_catalog.pg_trigger t
              WHERE t.tgrelid='public.users'::regclass
                AND t.tgname='b2_enqueue_account_deletion'
                AND NOT t.tgisinternal
          ),
          EXISTS (
              SELECT 1 FROM pg_catalog.pg_trigger t
              JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid
              JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
              WHERE t.tgrelid='public.users'::regclass
                AND t.tgname='b2_protect_maintainer_account'
                AND n.nspname='vervfy_b2'
                AND p.proname='protect_maintainer_account'
                AND NOT t.tgisinternal
          )
    """)).one()
    if tuple(triggers) != (True, True):
        raise RuntimeError("0064 existing account deletion triggers are missing")

    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0064 changed a physical deletion gate")


def downgrade():
    raise RuntimeError(
        "0064 is forward-only; Owner A deletion protections must remain in force"
    )
