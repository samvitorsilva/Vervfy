"""Serialize upload finalization with account-deletion snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0063_upload_finalization_deletion_lock"
down_revision = "0062_b2_deletion_all_accounts"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
STORAGE_OWNER = "vervfy_storage_lifecycle_owner"
B2_OWNER = "vervfy_b2_deletion_owner"
APP_RUNTIME = "app_runtime"
B2_WORKER = "b2_deletion_worker"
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
        raise RuntimeError("0063 requires PostgreSQL")

    identity = bind.execute(
        sa.text("SELECT session_user,current_user,current_database()")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0063 must run through the direct vervfy_prod_migrator login"
        )
    revision_rows = bind.execute(
        sa.text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision_rows != ["0062_b2_deletion_all_accounts"]:
        raise RuntimeError("0063 requires the exact 0062 Alembic revision")

    for role in (STORAGE_OWNER, B2_OWNER):
        if not bind.execute(
            sa.text("SELECT pg_catalog.pg_has_role(current_user,:role,'SET')"),
            {"role": role},
        ).scalar_one():
            raise RuntimeError(f"0063 migration login cannot SET ROLE to {role}")

    restricted_b2_owner = bind.execute(
        sa.text("""
            SELECT NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
               AND NOT rolcreatedb AND NOT rolcreaterole
            FROM pg_catalog.pg_roles WHERE rolname=:role
        """),
        {"role": B2_OWNER},
    ).scalar_one_or_none()
    if restricted_b2_owner is not True:
        raise RuntimeError("0063 requires the restricted B2 deletion owner role")

    storage_owner_can_create = bind.execute(
        sa.text("""
            SELECT pg_catalog.has_schema_privilege(
                :owner,'vervfy_storage','CREATE'
            )
        """),
        {"owner": STORAGE_OWNER},
    ).scalar_one()
    if not storage_owner_can_create:
        raise RuntimeError(
            "0063 requires the DBA-provisioned temporary CREATE privilege "
            "for vervfy_storage_lifecycle_owner"
        )

    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0063 requires both physical deletion gates to remain closed")

    # The migration login owns vervfy_b2. CREATE is temporary and is revoked
    # before commit; the helper is not exposed to either runtime or worker.
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {B2_OWNER}")
    op.execute(f"SET LOCAL ROLE {B2_OWNER}")
    op.execute(f"""
        CREATE FUNCTION vervfy_b2.promote_deleted_upload(
            p_owner text,p_object uuid,p_version text
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE
            v_request_id uuid;
            v_source_state text;
            v_status text;
            v_version text;
            v_object_key text;
        BEGIN
            IF p_owner IS NULL OR p_owner !~ '^[A-Za-z0-9_-]{{1,32}}$'
               OR current_setting('app.current_user_id',true)
                    IS DISTINCT FROM p_owner
               OR p_object IS NULL
               OR p_version IS NULL
               OR length(p_version) NOT BETWEEN 1 AND 1024
               OR p_version='null' THEN
                RAISE EXCEPTION 'B2 deleted-upload finalization denied'
                    USING ERRCODE='42501';
            END IF;

            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(p_owner,{LOCK_SEED})
            );
            SELECT r.id,i.source_state,i.status,i.provider_version_id,i.object_key
              INTO STRICT v_request_id,v_source_state,v_status,v_version,v_object_key
              FROM vervfy_b2.account_deletion_requests AS r
              JOIN vervfy_b2.account_deletion_items AS i ON i.request_id=r.id
             WHERE r.owner=p_owner AND i.object_id=p_object
             FOR UPDATE OF r,i;

            IF v_object_key IS DISTINCT FROM 'media/'||p_object::text THEN
                RAISE EXCEPTION 'B2 deleted-upload identity mismatch'
                    USING ERRCODE='55000';
            END IF;

            IF v_source_state='held' AND v_status='held'
               AND v_version IS NULL THEN
                UPDATE vervfy_b2.account_deletion_items
                   SET source_state='ready',
                       provider_version_id=p_version,
                       status='pending',
                       next_attempt_at=pg_catalog.clock_timestamp(),
                       failure_code=NULL,
                       lease_token=NULL,
                       lease_expires_at=NULL,
                       updated_at=pg_catalog.clock_timestamp()
                 WHERE request_id=v_request_id AND object_id=p_object
                   AND source_state='held' AND status='held'
                   AND provider_version_id IS NULL;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'B2 held upload obligation changed'
                        USING ERRCODE='55000';
                END IF;
                PERFORM vervfy_b2.refresh_account_deletion_request(v_request_id);
            ELSIF v_source_state='ready' AND v_version=p_version THEN
                -- A retry is idempotent; in particular, do not reopen items
                -- already under manual review or already verified absent.
                RETURN;
            ELSE
                RAISE EXCEPTION 'B2 deleted-upload obligation is not eligible'
                    USING ERRCODE='55000';
            END IF;
        END
        $b2$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
          vervfy_b2.promote_deleted_upload(text,uuid,text) FROM PUBLIC
    """)
    op.execute(f"""
        GRANT EXECUTE ON FUNCTION
          vervfy_b2.promote_deleted_upload(text,uuid,text) TO {STORAGE_OWNER}
    """)
    op.execute(f"""
        REVOKE EXECUTE ON FUNCTION
          vervfy_b2.promote_deleted_upload(text,uuid,text)
          FROM {APP_RUNTIME},{B2_WORKER},{MIGRATOR}
    """)
    op.execute("RESET ROLE")

    # Preserve the latest reconciliation and integrity checks from 0051.
    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_storage.advance_upload(
            p_object uuid,p_token uuid,p_next text
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE
            obj vervfy_storage.objects%ROWTYPE;
            actor text:=current_setting('app.current_user_id',true);
        BEGIN
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{{1,32}}$' THEN
                RAISE EXCEPTION 'Storage reservation denied'
                    USING ERRCODE='42501';
            END IF;
            IF p_next='ready' THEN
                PERFORM pg_catalog.pg_advisory_xact_lock(
                    pg_catalog.hashtextextended(actor,{LOCK_SEED})
                );
            END IF;

            SELECT * INTO STRICT obj FROM vervfy_storage.objects
             WHERE id=p_object FOR UPDATE;
            IF obj.tenant_id IS DISTINCT FROM actor
               OR p_token IS NULL
               OR obj.reservation_token IS DISTINCT FROM p_token
               OR obj.classification<>'managed' THEN
                RAISE EXCEPTION 'Storage reservation denied'
                    USING ERRCODE='42501';
            END IF;

            IF p_next='uploading' AND obj.state='reserved' THEN
                UPDATE vervfy_storage.objects SET
                    state='uploading',
                    reconcile_lease_until=pg_catalog.clock_timestamp()
                        +interval '5 minutes'
                 WHERE id=p_object;
            ELSIF p_next='ready' AND obj.state='uploading' THEN
                UPDATE vervfy_storage.objects SET
                    state='ready',upload_verified=true,
                    integrity_state='verified',reconcile_lease_until=NULL
                 WHERE id=p_object;
            ELSIF p_next='ready' AND obj.state='ready'
                  AND obj.upload_verified
                  AND obj.integrity_state='verified' THEN
                NULL;
            ELSIF p_next='hold' AND obj.state IN ('reserved','uploading') THEN
                UPDATE vervfy_storage.objects SET
                    state='hold',reconcile_lease_until=NULL
                 WHERE id=p_object;
                PERFORM vervfy_storage._queue(p_object,obj.tenant_id);
            ELSE
                RAISE EXCEPTION 'Storage transition denied'
                    USING ERRCODE='55000';
            END IF;

            IF p_next='ready' AND EXISTS(
                SELECT 1 FROM vervfy_storage.cleanup_jobs
                 WHERE object_id=p_object AND state='held'
            ) THEN
                PERFORM vervfy_storage._queue(p_object,actor);
            END IF;
        END
        $$
    """)
    op.execute("RESET ROLE")

    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {STORAGE_OWNER}")
    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.mark_object_ready(
            p_id uuid,p_version text
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE
            actor text:=current_setting('app.current_user_id',true);
            account_exists boolean;
            object_state text;
            object_version text;
        BEGIN
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{{1,32}}$'
               OR p_id IS NULL
               OR p_version IS NULL
               OR length(p_version) NOT BETWEEN 1 AND 1024
               OR p_version='null' THEN
                RAISE EXCEPTION 'Invalid B2 version'
                    USING ERRCODE='22023';
            END IF;
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(actor,{LOCK_SEED})
            );

            SELECT EXISTS(
                SELECT 1 FROM public.users WHERE id=actor
            ) INTO account_exists;
            IF account_exists THEN
                actor:=vervfy_b2.require_enabled_actor();
            END IF;

            SELECT state,version INTO STRICT object_state,object_version
              FROM vervfy_b2.objects
             WHERE id=p_id AND owner=actor FOR UPDATE;
            IF object_state='held' AND object_version IS NULL THEN
                UPDATE vervfy_b2.objects
                   SET state='ready',version=p_version
                 WHERE id=p_id AND owner=actor
                   AND state='held' AND version IS NULL;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'B2 allocation changed state'
                        USING ERRCODE='55000';
                END IF;
            ELSIF object_state='ready' AND object_version=p_version THEN
                NULL;
            ELSE
                RAISE EXCEPTION 'B2 allocation is not the matching held upload'
                    USING ERRCODE='42501';
            END IF;

            IF NOT account_exists THEN
                PERFORM vervfy_b2.promote_deleted_upload(actor,p_id,p_version);
            END IF;
        END
        $b2$
    """)
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {STORAGE_OWNER}")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {B2_OWNER}")

    # Fail closed if routine ownership, security context, grants, or either
    # physical deletion gate changed during the migration.
    function_state = bind.execute(sa.text("""
        SELECT
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          p.proconfig,
          pg_catalog.has_function_privilege(:runtime,p.oid,'EXECUTE'),
          EXISTS (
              SELECT 1 FROM pg_catalog.aclexplode(
                  COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
              ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
          ),
          pg_catalog.pg_get_functiondef(p.oid)
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_storage' AND p.proname='advance_upload'
          AND pg_catalog.oidvectortypes(p.proargtypes)='uuid, uuid, text'
    """), {
        "runtime": APP_RUNTIME,
    }).one_or_none()
    if function_state is None or tuple(function_state[:5]) != (
        STORAGE_OWNER, True, ["search_path=pg_catalog, pg_temp"], True, False
    ):
        raise RuntimeError("0063 Supabase finalization security postflight failed")
    normalized_supabase_function = "".join(function_state[5].split())
    if (
        "hashtextextended(actor,94855734117977)"
        not in normalized_supabase_function
        or "vervfy_storage._queue(p_object,actor)"
        not in normalized_supabase_function
    ):
        raise RuntimeError("0063 Supabase finalization lock/requeue postflight failed")

    b2_state = bind.execute(sa.text("""
        SELECT
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          p.proconfig,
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
        WHERE n.nspname='vervfy_b2' AND p.proname='mark_object_ready'
          AND pg_catalog.oidvectortypes(p.proargtypes)='uuid, text'
    """), {"runtime": APP_RUNTIME, "worker": B2_WORKER}).one_or_none()
    if b2_state is None or tuple(b2_state[:6]) != (
        STORAGE_OWNER, True, ["search_path=pg_catalog, pg_temp"], True, False, False
    ):
        raise RuntimeError("0063 B2 finalization security postflight failed")
    if (
        "promote_deleted_upload(actor,p_id,p_version)"
        not in "".join(b2_state[6].split())
    ):
        raise RuntimeError("0063 B2 exact-version promotion postflight failed")

    helper_acl = bind.execute(sa.text("""
        SELECT
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          p.proconfig,
          pg_catalog.has_function_privilege(:storage_owner,p.oid,'EXECUTE'),
          pg_catalog.has_function_privilege(:runtime,p.oid,'EXECUTE'),
          pg_catalog.has_function_privilege(:worker,p.oid,'EXECUTE'),
          pg_catalog.has_function_privilege(:migrator,p.oid,'EXECUTE'),
          EXISTS (
              SELECT 1 FROM pg_catalog.aclexplode(
                  COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
              ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
          )
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2' AND p.proname='promote_deleted_upload'
          AND pg_catalog.oidvectortypes(p.proargtypes)='text, uuid, text'
    """), {
        "storage_owner": STORAGE_OWNER,
        "runtime": APP_RUNTIME,
        "worker": B2_WORKER,
        "migrator": MIGRATOR,
    }).one_or_none()
    if helper_acl is None or tuple(helper_acl) != (
        B2_OWNER, True, ["search_path=pg_catalog, pg_temp"],
        True, False, False, False, False,
    ):
        raise RuntimeError("0063 B2 promotion helper ACL postflight failed")

    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0063 changed a physical deletion gate")


def downgrade():
    raise RuntimeError(
        "0063 is forward-only; upload finalization locks and cleanup obligations "
        "must be retained"
    )
