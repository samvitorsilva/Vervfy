"""Restore global claims for all eligible requests except the protected owner.

The global deletion gate remains closed; this changes eligibility only.
"""

import sqlalchemy as sa
from alembic import op

revision = "0062_b2_deletion_all_accounts"
down_revision = "0061_b2_deletion_held_item_replay"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
OWNER = "vervfy_b2_deletion_owner"
WORKER = "b2_deletion_worker"
PROTECTED_OWNER = "b9bebd0b06e541d6889224e6e9fb88a6"
HELD_OWNER = "9db0e131461940ec9d3fc22654e13346"
HELD_OWNER_ITEM_BASELINE = (81, 59, 22, 59)
GATE_WRITE_LOCK_SQL = (
    "LOCK TABLE vervfy_b2.account_deletion_gate IN ACCESS EXCLUSIVE MODE"
)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0062 requires PostgreSQL")
    identity = bind.execute(sa.text(
        "SELECT session_user,current_user,current_database()"
    )).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0062 must run through the direct vervfy_prod_migrator login"
        )
    revision_rows = bind.execute(sa.text(
        "SELECT version_num FROM public.alembic_version"
    )).scalars().all()
    if revision_rows != ["0061_b2_deletion_held_item_replay"]:
        raise RuntimeError("0062 requires the exact 0061 Alembic revision")
    if not bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')
    """), {"owner": OWNER}).scalar_one():
        raise RuntimeError("0062 migration login cannot SET ROLE to deletion owner")

    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(GATE_WRITE_LOCK_SQL)
    op.execute("RESET ROLE")
    op.execute("LOCK TABLE public.users IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(
        "LOCK TABLE vervfy_b2.account_deletion_items "
        "IN SHARE ROW EXCLUSIVE MODE"
    )
    gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one_or_none()
    protected_leases = bind.execute(sa.text("""
        SELECT count(*)
          FROM vervfy_b2.account_deletion_items i
          JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
         WHERE r.owner=:protected_owner
           AND i.status IN ('leased','deleting','verifying')
    """), {"protected_owner": PROTECTED_OWNER}).scalar_one()
    held_owner_leases = bind.execute(sa.text("""
        SELECT count(*)
          FROM vervfy_b2.account_deletion_items i
          JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
         WHERE r.owner=:held_owner
           AND i.status IN ('leased','deleting','verifying')
    """), {"held_owner": HELD_OWNER}).scalar_one()
    owner_a_inventory = bind.execute(sa.text("""
        SELECT count(*),
               count(*) FILTER (WHERE i.status='done'),
               count(*) FILTER (WHERE i.status='held'),
               count(*) FILTER (
                   WHERE i.status='done' AND i.verified_absent_at IS NOT NULL
               )
          FROM vervfy_b2.account_deletion_items i
          JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
         WHERE r.owner=:held_owner
    """), {"held_owner": HELD_OWNER}).one()
    owner_a_request_status = bind.execute(sa.text("""
        SELECT status
          FROM vervfy_b2.account_deletion_requests
         WHERE owner=:held_owner
    """), {"held_owner": HELD_OWNER}).scalar_one_or_none()
    op.execute("RESET ROLE")
    if gate is not False:
        raise RuntimeError("0062 requires the B2 deletion gate to remain closed")
    if protected_leases or held_owner_leases:
        raise RuntimeError(
            "0062 refuses activation while maintainer or Owner A B2 leases remain"
        )
    if (
        tuple(owner_a_inventory) != HELD_OWNER_ITEM_BASELINE
        or owner_a_request_status != "held"
    ):
        raise RuntimeError(
            "0062 requires Owner A's reviewed 59 verified-done and 22 held "
            "items, with the request held"
        )

    current_function = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),
               p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(
                   :worker,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   'app_runtime',p.oid,'EXECUTE'
               )
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'vervfy_b2.claim_account_deletion_items(integer,integer)'
        )
    """), {"worker": WORKER}).one_or_none()
    if current_function is None or tuple(current_function) != (
        OWNER, True, ["search_path=pg_catalog, pg_temp"], True, False
    ):
        raise RuntimeError(
            "0062 found unexpected claim-function ownership, security, or grants"
        )

    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    owner_a_final = bind.execute(sa.text(f"""
        SELECT count(*) FILTER (WHERE i.status='held'),
               count(*) FILTER (WHERE i.status='done'),
               count(*),
               count(*) FILTER (
                   WHERE i.status='done' AND i.verified_absent_at IS NOT NULL
               )
          FROM vervfy_b2.account_deletion_items i
          JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
         WHERE r.owner='{HELD_OWNER}'
    """)).one()
    owner_a_final_request_status = bind.execute(sa.text(f"""
        SELECT status
          FROM vervfy_b2.account_deletion_requests
         WHERE owner='{HELD_OWNER}'
    """)).scalar_one_or_none()
    if (
        tuple(owner_a_final) != (22, 59, 81, 59)
        or owner_a_final_request_status != "held"
    ):
        raise RuntimeError(
            "0062 failed to preserve Owner A's verified-done and held baseline"
        )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items(
            p_limit integer,p_lease_seconds integer
        ) RETURNS TABLE(
            request_id uuid,object_id uuid,object_key text,
            provider_version_id text,size bigint,digest text,
            content_type text,attempt_count smallint,lease_token uuid
        )
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE gate_enabled boolean;
                exhausted_request_id uuid;
        BEGIN
            IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50
               OR p_lease_seconds IS NULL
               OR p_lease_seconds NOT BETWEEN 30 AND 900 THEN
                RAISE EXCEPTION 'Invalid B2 deletion lease request'
                    USING ERRCODE='22023';
            END IF;

            SELECT enabled INTO STRICT gate_enabled
              FROM vervfy_b2.account_deletion_gate
             WHERE singleton;
            IF NOT gate_enabled THEN
                RAISE EXCEPTION 'B2 account deletion is disabled'
                    USING ERRCODE='55000';
            END IF;

            FOR exhausted_request_id IN
                WITH exhausted AS (
                    UPDATE vervfy_b2.account_deletion_items i
                       SET status='held',
                           lease_token=NULL,
                           lease_expires_at=NULL,
                           failure_code='manual_review',
                           updated_at=pg_catalog.clock_timestamp()
                     WHERE i.attempt_count>=100
                       AND EXISTS (
                           SELECT 1
                             FROM vervfy_b2.account_deletion_requests r
                            WHERE r.id=i.request_id
                              AND r.owner NOT IN (
                                  '{PROTECTED_OWNER}','{HELD_OWNER}'
                              )
                       )
                       AND (
                           i.status IN ('pending','retry')
                           OR (
                               i.status IN ('leased','deleting','verifying')
                               AND i.lease_expires_at<=pg_catalog.clock_timestamp()
                           )
                       )
                    RETURNING i.request_id
                )
                SELECT DISTINCT exhausted.request_id FROM exhausted
            LOOP
                PERFORM vervfy_b2.refresh_account_deletion_request(
                    exhausted_request_id
                );
            END LOOP;

            RETURN QUERY
            WITH candidates AS (
                SELECT i.request_id,i.object_id
                  FROM vervfy_b2.account_deletion_items i
                  JOIN vervfy_b2.account_deletion_requests r
                    ON r.id=i.request_id
                 WHERE r.status IN ('pending','processing','held')
                   AND r.owner NOT IN (
                       '{PROTECTED_OWNER}','{HELD_OWNER}'
                   )
                   AND i.source_state='ready'
                   AND i.attempt_count<100
                   AND (
                       (
                           i.status IN ('pending','retry')
                           AND i.next_attempt_at<=pg_catalog.clock_timestamp()
                       )
                       OR (
                           i.status IN ('leased','deleting','verifying')
                           AND i.lease_expires_at<=pg_catalog.clock_timestamp()
                       )
                   )
                 ORDER BY i.next_attempt_at,i.created_at,i.request_id,i.object_id
                 LIMIT p_limit
                 FOR UPDATE OF i SKIP LOCKED
            ),
            claimed AS (
                UPDATE vervfy_b2.account_deletion_items i
                   SET status='leased',
                       lease_token=pg_catalog.gen_random_uuid(),
                       lease_expires_at=pg_catalog.clock_timestamp()
                           +pg_catalog.make_interval(secs=>p_lease_seconds),
                       attempt_count=i.attempt_count+1,
                       last_attempt_at=pg_catalog.clock_timestamp(),
                       failure_code=CASE
                           WHEN i.status IN ('leased','deleting','verifying')
                           THEN 'lease_expired'
                           ELSE i.failure_code
                       END,
                       updated_at=pg_catalog.clock_timestamp()
                  FROM candidates c
                 WHERE i.request_id=c.request_id
                   AND i.object_id=c.object_id
                RETURNING i.*
            ),
            request_updates AS (
                UPDATE vervfy_b2.account_deletion_requests r
                   SET status='processing',
                       updated_at=pg_catalog.clock_timestamp()
                 WHERE r.id IN (SELECT DISTINCT c.request_id FROM claimed c)
                   AND r.status IN ('pending','processing','held')
                RETURNING r.id
            )
            SELECT c.request_id,c.object_id,c.object_key,c.provider_version_id,
                   c.size,c.digest,c.content_type,c.attempt_count,c.lease_token
              FROM claimed c
              JOIN request_updates u ON u.id=c.request_id;
        END
        $b2$
    """)
    op.execute(f"""
        CREATE FUNCTION vervfy_b2.protect_maintainer_account()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            IF OLD.id='{PROTECTED_OWNER}' THEN
                RAISE EXCEPTION 'Protected Vervfy account cannot be deleted'
                    USING ERRCODE='42501';
            END IF;
            RETURN OLD;
        END
        $b2$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION "
        "vervfy_b2.protect_maintainer_account() FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "vervfy_b2.protect_maintainer_account() TO vervfy_prod_migrator"
    )
    op.execute("RESET ROLE")
    op.execute("""
        CREATE TRIGGER b2_protect_maintainer_account
        BEFORE DELETE ON public.users
        FOR EACH ROW EXECUTE FUNCTION vervfy_b2.protect_maintainer_account()
    """)
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION "
        "vervfy_b2.protect_maintainer_account() FROM vervfy_prod_migrator"
    )
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")
    op.execute("RESET ROLE")

    verified = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),
               p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(
                   :worker,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   'app_runtime',p.oid,'EXECUTE'
               ),
               pg_catalog.pg_get_functiondef(p.oid)
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'vervfy_b2.claim_account_deletion_items(integer,integer)'
        )
    """), {"worker": WORKER}).one_or_none()
    if verified is None or tuple(verified[:5]) != (
        OWNER, True, ["search_path=pg_catalog, pg_temp"], True, False
    ):
        raise RuntimeError("0062 claim-function security postflight failed")
    definition = verified[5]
    if "r.status IN ('pending','processing','held')" not in definition:
        raise RuntimeError("0062 claim function does not include held requests")
    normalized_definition = "".join(definition.split())
    if (
        f"r.ownerNOTIN('{PROTECTED_OWNER}','{HELD_OWNER}')"
        not in normalized_definition
    ):
        raise RuntimeError(
            "0062 claim function does not protect the maintainer and Owner A"
        )
    protection = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),
               p.prosecdef,p.proconfig,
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
                     ) acl
                    WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
               ),
               EXISTS (
                   SELECT 1
                     FROM pg_catalog.pg_trigger t
                    WHERE t.tgfoid=p.oid
                      AND t.tgrelid='public.users'::regclass
                      AND t.tgname='b2_protect_maintainer_account'
                      AND NOT t.tgisinternal
               ),
               pg_catalog.pg_get_functiondef(p.oid)
          FROM pg_catalog.pg_proc p
         WHERE p.oid=pg_catalog.to_regprocedure(
             'vervfy_b2.protect_maintainer_account()'
         )
    """), {"migrator": MIGRATOR, "worker": WORKER}).one_or_none()
    if protection is None or tuple(protection[:8]) != (
        OWNER,
        True,
        ["search_path=pg_catalog, pg_temp"],
        False,
        False,
        False,
        False,
        True,
    ) or PROTECTED_OWNER not in protection[8]:
        raise RuntimeError(
            "0062 maintainer account protection postflight failed "
            f"(catalog={tuple(protection[:8]) if protection else None!r}, "
            f"owner_guard={bool(protection and PROTECTED_OWNER in protection[8])})"
        )

    op.execute(f"SET LOCAL ROLE {OWNER}")
    final_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one_or_none()
    op.execute("RESET ROLE")
    if final_gate is not False:
        raise RuntimeError("0062 unexpectedly changed the B2 deletion gate")


def downgrade():
    raise RuntimeError(
        "0062 is forward-only; restore global claim eligibility through a "
        "separately reviewed corrective migration"
    )
