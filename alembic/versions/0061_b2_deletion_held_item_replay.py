"""Add a narrowly scoped, migration-only replay path for held B2 deletion items.

The function can requeue one explicitly identified eligible item. It never
changes object identity, provider version pins, source eligibility, or attempt
history, and it does not alter the account-deletion gate.
"""

import sqlalchemy as sa
from alembic import op

revision = "0061_b2_deletion_held_item_replay"
down_revision = "0060_b2_deletion_item_scoped_claims"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
OWNER = "vervfy_b2_deletion_owner"
WORKER = "b2_deletion_worker"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0061 requires PostgreSQL")

    identity = bind.execute(sa.text(
        "SELECT session_user,current_user,current_database()"
    )).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0061 must run through the direct vervfy_prod_migrator login"
        )

    revision_rows = bind.execute(sa.text(
        "SELECT version_num FROM public.alembic_version"
    )).scalars().all()
    if revision_rows != ["0060_b2_deletion_item_scoped_claims"]:
        raise RuntimeError("0061 requires the exact 0060 Alembic revision")

    can_set_owner = bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:role_name,'SET')
    """), {"role_name": OWNER}).scalar_one()
    if not can_set_owner:
        raise RuntimeError("0061 migration login cannot SET ROLE to deletion owner")

    owner_is_restricted = bind.execute(sa.text("""
        SELECT NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
           AND NOT rolcreatedb AND NOT rolcreaterole
        FROM pg_catalog.pg_roles WHERE rolname=:role_name
    """), {"role_name": OWNER}).scalar_one_or_none()
    if owner_is_restricted is not True:
        raise RuntimeError("0061 requires the restricted B2 deletion owner role")

    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE FUNCTION vervfy_b2.requeue_account_deletion_item(
            p_request_id uuid,
            p_object_id uuid
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE
            v_source_state text;
            v_status text;
            v_failure_code text;
            v_object_key text;
            v_version_id text;
            v_attempt_count smallint;
        BEGIN
            IF session_user <> 'vervfy_prod_migrator'
               OR p_request_id IS NULL OR p_object_id IS NULL THEN
                RAISE EXCEPTION 'B2 deletion replay requires the migration identity and an exact item'
                    USING ERRCODE='42501';
            END IF;

            SELECT source_state,status,failure_code,object_key,
                   provider_version_id,attempt_count
              INTO STRICT v_source_state,v_status,v_failure_code,v_object_key,
                          v_version_id,v_attempt_count
              FROM vervfy_b2.account_deletion_items
             WHERE request_id=p_request_id AND object_id=p_object_id
             FOR UPDATE;

            IF v_source_state IS DISTINCT FROM 'ready'
               OR v_status IS DISTINCT FROM 'held'
               OR v_failure_code IS DISTINCT FROM 'manual_review'
               OR v_version_id IS NULL
               OR v_version_id = 'null'
               OR length(v_version_id) NOT BETWEEN 1 AND 1024
               OR v_object_key IS DISTINCT FROM 'media/' || p_object_id::text
               OR v_attempt_count IS NULL
               OR v_attempt_count >= 100 THEN
                RAISE EXCEPTION 'B2 deletion item is not eligible for replay'
                    USING ERRCODE='55000';
            END IF;

            UPDATE vervfy_b2.account_deletion_items
               SET status='retry',
                   next_attempt_at=pg_catalog.clock_timestamp(),
                   failure_code=NULL,
                   lease_token=NULL,
                   lease_expires_at=NULL,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id;

            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
            RETURN true;
        END
        $b2$
    """)
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")

    op.execute("""
        REVOKE ALL ON FUNCTION
          vervfy_b2.requeue_account_deletion_item(uuid,uuid) FROM PUBLIC
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION
          vervfy_b2.requeue_account_deletion_item(uuid,uuid)
          TO vervfy_prod_migrator
    """)
    op.execute("""
        REVOKE EXECUTE ON FUNCTION
          vervfy_b2.requeue_account_deletion_item(uuid,uuid)
          FROM b2_deletion_worker,app_runtime
    """)

    verified = bind.execute(sa.text("""
        SELECT
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          p.proconfig,
          pg_catalog.has_function_privilege(
            :migrator,p.oid,'EXECUTE'
          ),
          pg_catalog.has_function_privilege(
            :worker,p.oid,'EXECUTE'
          ),
          pg_catalog.has_function_privilege(
            'app_runtime',p.oid,'EXECUTE'
          ),
          EXISTS (
            SELECT 1
            FROM pg_catalog.aclexplode(
              COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
            ) AS acl
            WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
          )
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
          'vervfy_b2.requeue_account_deletion_item(uuid,uuid)'
        )
    """), {"migrator": MIGRATOR, "worker": WORKER}).one_or_none()
    expected = (
        OWNER, True, ["search_path=pg_catalog, pg_temp"],
        True, False, False, False,
    )
    if verified is None or tuple(verified) != expected:
        raise RuntimeError("0061 B2 replay function security postflight failed")

    op.execute(f"SET LOCAL ROLE {OWNER}")
    gate_enabled = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate
        WHERE singleton
    """)).scalar_one_or_none()
    op.execute("RESET ROLE")
    if gate_enabled is not True:
        raise RuntimeError("0061 unexpectedly found the B2 deletion gate disabled")


def downgrade():
    raise RuntimeError(
        "0061 is forward-only; replay permissions and deletion obligations "
        "must be retained"
    )
