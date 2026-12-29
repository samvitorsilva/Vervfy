"""Make B2 account deletion eligibility owner-independent and item-scoped.

Forward-only correction for the 0059 claim-scope migration. No queue rows,
provider objects, or activation gates are changed by this migration.
"""

import sqlalchemy as sa
from alembic import op

revision = "0060_b2_deletion_item_scoped_claims"
down_revision = "0059_b2_deletion_claim_scope"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
OWNER = "vervfy_b2_deletion_owner"
WORKER = "b2_deletion_worker"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0060 requires PostgreSQL")

    identity = bind.execute(sa.text(
        "SELECT session_user,current_user,current_database()"
    )).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0060 must run through the direct vervfy_prod_migrator login"
        )

    revision_rows = bind.execute(sa.text(
        "SELECT version_num FROM public.alembic_version"
    )).scalars().all()
    if revision_rows != ["0059_b2_deletion_claim_scope"]:
        raise RuntimeError("0060 requires the exact 0059 Alembic revision")

    can_set_owner = bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:role_name,'SET')
    """), {"role_name": OWNER}).scalar_one()
    if not can_set_owner:
        raise RuntimeError("0060 migration login cannot SET ROLE to deletion owner")

    # 0058 removed direct migrator access to the protected B2 gate.
    op.execute(f"SET LOCAL ROLE {OWNER}")
    gate = bind.execute(sa.text("""
        SELECT enabled
        FROM vervfy_b2.account_deletion_gate
        WHERE singleton
    """)).scalar_one_or_none()
    op.execute("RESET ROLE")
    if gate is not False:
        raise RuntimeError("0060 requires the B2 account-deletion gate to remain closed")

    function_security = bind.execute(sa.text("""
        SELECT
          p.proname,
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          p.proconfig,
          pg_catalog.has_function_privilege(
            :worker, p.oid, 'EXECUTE'
          ),
          pg_catalog.has_function_privilege(
            'app_runtime', p.oid, 'EXECUTE'
          )
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2'
          AND p.oid IN (
            pg_catalog.to_regprocedure(
              'vervfy_b2.claim_account_deletion_items(integer,integer)'
            ),
            pg_catalog.to_regprocedure(
              'vervfy_b2.refresh_account_deletion_request(uuid)'
            )
          )
        ORDER BY p.proname
    """), {"worker": WORKER}).all()
    expected = [
        ("claim_account_deletion_items", OWNER, True,
         ["search_path=pg_catalog, pg_temp"], True, False),
        ("refresh_account_deletion_request", OWNER, True,
         ["search_path=pg_catalog, pg_temp"], False, False),
    ]
    if [tuple(row) for row in function_security] != expected:
        raise RuntimeError(
            "0060 found unexpected deletion-function ownership, security, or grants"
        )

    # 0057 removed the owner's temporary schema CREATE privilege after
    # installing the original functions. Re-provision it only for this
    # reviewed replacement, then revoke it before the migration commits.
    # The migration login is the schema owner and performs both privilege
    # transitions; the SECURITY DEFINER owner receives no table grants.
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")

    op.execute("""
        CREATE OR REPLACE FUNCTION vervfy_b2.refresh_account_deletion_request(
            p_request_id uuid
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            UPDATE vervfy_b2.account_deletion_requests r
               SET status=CASE
                   WHEN NOT EXISTS (
                       SELECT 1
                       FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id
                         AND i.status<>'done'
                   ) THEN 'completed'
                   WHEN EXISTS (
                       SELECT 1
                       FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id
                         AND i.status IN ('leased','deleting','verifying')
                   ) THEN 'processing'
                   WHEN EXISTS (
                       SELECT 1
                       FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id
                         AND i.status IN ('pending','retry')
                   ) THEN 'pending'
                   WHEN EXISTS (
                       SELECT 1
                       FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id
                         AND i.status='held'
                   ) THEN 'held'
                   ELSE 'pending'
               END,
               updated_at=pg_catalog.clock_timestamp()
             WHERE r.id=p_request_id;
        END
        $b2$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items(
            p_limit integer, p_lease_seconds integer
        ) RETURNS TABLE(
            request_id uuid, object_id uuid, object_key text,
            provider_version_id text, size bigint, digest text,
            content_type text, attempt_count smallint, lease_token uuid
        )
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE gate_enabled boolean;
                exhausted_request_id uuid;
        BEGIN
            IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50
               OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 900 THEN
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

            -- Exhausted work is held per item. It does not block other items
            -- belonging to the same request or other account requests.
            -- Exhausted work is held per item, then each affected parent
            -- is refreshed so its aggregate status cannot remain stale.
            FOR exhausted_request_id IN
                WITH exhausted AS (
                    UPDATE vervfy_b2.account_deletion_items i
                       SET status='held',
                           lease_token=NULL,
                           lease_expires_at=NULL,
                           failure_code='manual_review',
                           updated_at=pg_catalog.clock_timestamp()
                     WHERE i.attempt_count>=100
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

    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")

    verified = bind.execute(sa.text("""
        SELECT
          p.proname,
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          p.proconfig,
          pg_catalog.has_function_privilege(
            :worker, p.oid, 'EXECUTE'
          ),
          pg_catalog.has_function_privilege(
            'app_runtime', p.oid, 'EXECUTE'
          )
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='vervfy_b2'
          AND p.oid IN (
            pg_catalog.to_regprocedure(
              'vervfy_b2.claim_account_deletion_items(integer,integer)'
            ),
            pg_catalog.to_regprocedure(
              'vervfy_b2.refresh_account_deletion_request(uuid)'
            )
          )
        ORDER BY p.proname
    """), {"worker": WORKER}).all()
    if [tuple(row) for row in verified] != expected:
        raise RuntimeError("0060 deletion-function security postflight failed")

    op.execute(f"SET LOCAL ROLE {OWNER}")
    final_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one_or_none()
    op.execute("RESET ROLE")
    if final_gate is not False:
        raise RuntimeError("0060 unexpectedly changed the B2 deletion gate")


def downgrade():
    raise RuntimeError(
        "0060 is forward-only; restore the prior function definitions through "
        "a separately reviewed corrective migration"
    )
