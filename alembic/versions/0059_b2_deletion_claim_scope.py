"""Expand the B2 deletion claim scope to the explicitly approved test accounts.

The migration is data-preserving: it does not release held items, mark objects
absent, call B2, or open either cleanup gate. The worker remains inert until a
separate operational activation is approved.
"""

import sqlalchemy as sa
from alembic import op

revision = "0059_b2_deletion_claim_scope"
down_revision = "0058_storage_cleanup_api_permissions"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
OWNER = "vervfy_b2_deletion_owner"
WORKER = "b2_deletion_worker"
LIFECYCLE_OWNER = "vervfy_storage_lifecycle_owner"

EXPECTED_UNPINNED_HELD = {
    "49852728-9d59-423a-b783-4f5652ac77b0",
    "61e92ad9-f9af-4d0d-b6ae-96d141a9e7c5",
    "65196c13-259c-49ea-9096-67b0eb6650ad",
    "7ff05c3f-8145-4418-becc-973f57944b9b",
    "a45f18a2-cc75-43b8-91d9-df14e645f389",
}
EXPECTED_PINNED_HELD = {
    "09c9630b-8fa3-46ed-8af9-ee17590a0c0b",
    "0bc3aed1-74c4-4fe3-b135-d86ba3e84686",
    "13543956-f748-4a9c-b470-b4ab6b157e06",
    "14003557-5ed3-4372-b7dc-d1120877a19d",
    "16134d48-ec43-49ea-9e35-0603213e0747",
}

APPROVED_REQUESTS = {
    "9db0e131461940ec9d3fc22654e13346": (
        "35830c00-51ba-4ec7-8193-ad8b23b4600e", 81
    ),
    "e1e10fe3a5454774acfbc7d154ee1fb7": (
        "7cca1fd2-a00b-442a-8c99-6715130355c0", 7
    ),
    "eadfc3eb782a480c8c2365c73d5a2bda": (
        "7aeabf72-9f35-444f-88e1-76c2a59e73fd", 9
    ),
}


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0059 requires PostgreSQL")

    identity = bind.execute(sa.text(
        "SELECT session_user,current_user,current_database()"
    )).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0059 must run through the direct vervfy_prod_migrator login"
        )

    revision_rows = bind.execute(sa.text(
        "SELECT version_num FROM public.alembic_version"
    )).scalars().all()
    if revision_rows != ["0058_storage_cleanup_api_permissions"]:
        raise RuntimeError("0059 requires the exact 0058 Alembic revision")

    if not bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:role_name,'SET')
    """), {"role_name": LIFECYCLE_OWNER}).scalar_one():
        raise RuntimeError("0059 migration login cannot SET ROLE to lifecycle owner")
    if not bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:role_name,'SET')
    """), {"role_name": OWNER}).scalar_one():
        raise RuntimeError("0059 migration login cannot SET ROLE to deletion owner")

    # 0058 deliberately removed the migrator's direct USAGE on
    # vervfy_storage. Read its gate only under its owning lifecycle role.
    op.execute(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    storage_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one()
    op.execute("RESET ROLE")
    if storage_gate is not False:
        raise RuntimeError("0059 requires the storage cleanup gate closed")

    # The deletion owner is the only intended read surface for the outbox.
    op.execute(f"SET LOCAL ROLE {OWNER}")
    b2_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one()
    if b2_gate is not False:
        raise RuntimeError("0059 requires the B2 deletion gate closed")

    owner_row = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),
               p.prosecdef,
               pg_catalog.has_function_privilege(
                   :worker,
                   'vervfy_b2.claim_account_deletion_items(integer,integer)',
                   'EXECUTE'
               )
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'vervfy_b2.claim_account_deletion_items(integer,integer)'
        )
    """), {"worker": WORKER}).one_or_none()
    if owner_row is None or tuple(owner_row) != (OWNER, True, True):
        raise RuntimeError(
            "0059 found unexpected claim-function ownership or worker EXECUTE grant"
        )

    actual = bind.execute(sa.text("""
        SELECT r.owner,r.id::text,count(i.object_id)::integer
        FROM vervfy_b2.account_deletion_requests r
        LEFT JOIN vervfy_b2.account_deletion_items i ON i.request_id=r.id
        GROUP BY r.owner,r.id
        ORDER BY r.owner
    """)).all()
    expected = sorted(
        (owner, request_id, count)
        for owner, (request_id, count) in APPROVED_REQUESTS.items()
    )
    if sorted(tuple(row) for row in actual) != expected:
        raise RuntimeError(
            "0059 requires exactly the three reviewed deletion requests "
            "and their expected object counts; no rows were changed"
        )

    inventory = bind.execute(sa.text("""
        SELECT
          count(*)::integer,
          count(*) FILTER (WHERE status='pending')::integer,
          count(*) FILTER (WHERE status='held')::integer,
          count(*) FILTER (WHERE status='done')::integer,
          count(*) FILTER (
            WHERE status='held' AND source_state='held'
              AND provider_version_id IS NULL
          )::integer,
          count(*) FILTER (
            WHERE status='held' AND source_state='ready'
              AND provider_version_id IS NOT NULL
              AND failure_code='manual_review'
          )::integer
        FROM vervfy_b2.account_deletion_items
    """)).one()
    if tuple(inventory) != (97, 87, 10, 0, 5, 5):
        raise RuntimeError(
            "0059 requires the reviewed 97-item inventory with all ten "
            "held items unchanged; no rows were changed"
        )

    ledger_mismatches = bind.execute(sa.text("""
        SELECT count(*)::integer
        FROM vervfy_b2.account_deletion_items i
        JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
        LEFT JOIN vervfy_b2.objects o ON o.id=i.object_id
        WHERE o.id IS NULL OR o.owner<>r.owner
           OR o.size<>i.size OR o.digest<>i.digest
           OR o.content_type<>i.content_type
           OR o.state<>i.source_state
           OR o.version IS DISTINCT FROM i.provider_version_id
    """)).scalar_one()
    cross_owner_mappings = bind.execute(sa.text("""
        SELECT count(*)::integer
        FROM vervfy_b2.account_deletion_items i
        JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
        WHERE EXISTS (
            SELECT 1 FROM vervfy_b2.track_objects t
            WHERE t.object_id=i.object_id AND t.owner<>r.owner
        ) OR EXISTS (
            SELECT 1 FROM vervfy_b2.artwork_objects a
            WHERE a.object_id=i.object_id AND a.owner<>r.owner
        )
    """)).scalar_one()
    if ledger_mismatches != 0 or cross_owner_mappings != 0:
        raise RuntimeError(
            "0059 found ledger identity drift or cross-owner references; "
            "no rows were changed"
        )

    # Execute CREATE OR REPLACE as the existing function owner. This preserves
    # the function's narrow owner and ACL; the worker still has no table DML.
    op.execute("""
        CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items(
            p_limit integer, p_lease_seconds integer
        ) RETURNS TABLE(
            request_id uuid, object_id uuid, object_key text,
            provider_version_id text, size bigint, digest text,
            content_type text, attempt_count smallint, lease_token uuid
        ) LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE gate_enabled boolean;
        BEGIN
            IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50
               OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 900 THEN
                RAISE EXCEPTION 'Invalid B2 deletion lease request'
                    USING ERRCODE='22023';
            END IF;
            SELECT enabled INTO STRICT gate_enabled
              FROM vervfy_b2.account_deletion_gate WHERE singleton;
            IF NOT gate_enabled THEN
                RAISE EXCEPTION 'B2 account deletion is disabled'
                    USING ERRCODE='55000';
            END IF;

            UPDATE vervfy_b2.account_deletion_items i
               SET status='held', lease_token=NULL, lease_expires_at=NULL,
                   failure_code='manual_review',
                   updated_at=pg_catalog.clock_timestamp()
             WHERE i.request_id IN (
                 SELECT r.id FROM vervfy_b2.account_deletion_requests r
                 WHERE r.owner IN (
                     '9db0e131461940ec9d3fc22654e13346',
                     'e1e10fe3a5454774acfbc7d154ee1fb7',
                     'eadfc3eb782a480c8c2365c73d5a2bda'
                 )
             )
               AND i.attempt_count>=100
               AND (
                   i.status IN ('pending','retry')
                   OR (i.status IN ('leased','deleting','verifying')
                       AND i.lease_expires_at<=pg_catalog.clock_timestamp())
               );

            UPDATE vervfy_b2.account_deletion_requests r
               SET status='held',updated_at=pg_catalog.clock_timestamp()
             WHERE r.owner IN (
                 '9db0e131461940ec9d3fc22654e13346',
                 'e1e10fe3a5454774acfbc7d154ee1fb7',
                 'eadfc3eb782a480c8c2365c73d5a2bda'
             )
               AND r.id IN (
                   SELECT DISTINCT i.request_id
                   FROM vervfy_b2.account_deletion_items i
                   WHERE i.status='held' AND i.failure_code='manual_review'
               );

            RETURN QUERY
            WITH candidates AS (
                SELECT i.request_id,i.object_id
                FROM vervfy_b2.account_deletion_items i
                JOIN vervfy_b2.account_deletion_requests r
                  ON r.id=i.request_id
                WHERE r.owner IN (
                    '9db0e131461940ec9d3fc22654e13346',
                    'e1e10fe3a5454774acfbc7d154ee1fb7',
                    'eadfc3eb782a480c8c2365c73d5a2bda'
                )
                  AND i.source_state='ready'
                  AND i.attempt_count<100
                  AND (
                      (i.status IN ('pending','retry')
                       AND i.next_attempt_at<=pg_catalog.clock_timestamp())
                      OR
                      (i.status IN ('leased','deleting','verifying')
                       AND i.lease_expires_at<=pg_catalog.clock_timestamp())
                  )
                ORDER BY i.next_attempt_at,i.created_at
                LIMIT p_limit
                FOR UPDATE OF i SKIP LOCKED
            ),
            claimed AS (
                UPDATE vervfy_b2.account_deletion_items i
                   SET status='leased',
                       lease_token=pg_catalog.gen_random_uuid(),
                       lease_expires_at=pg_catalog.clock_timestamp()
                           + pg_catalog.make_interval(secs=>p_lease_seconds),
                       attempt_count=i.attempt_count+1,
                       last_attempt_at=pg_catalog.clock_timestamp(),
                       failure_code=CASE
                           WHEN i.status IN ('leased','deleting','verifying')
                           THEN 'lease_expired'
                           ELSE i.failure_code
                       END,
                       updated_at=pg_catalog.clock_timestamp()
                  FROM candidates c
                 WHERE i.request_id=c.request_id AND i.object_id=c.object_id
                RETURNING i.*
            ),
            request_updates AS (
                UPDATE vervfy_b2.account_deletion_requests r
                   SET status='processing',updated_at=pg_catalog.clock_timestamp()
                 WHERE r.id IN (SELECT DISTINCT c.request_id FROM claimed c)
                   AND r.owner IN (
                       '9db0e131461940ec9d3fc22654e13346',
                       'e1e10fe3a5454774acfbc7d154ee1fb7',
                       'eadfc3eb782a480c8c2365c73d5a2bda'
                   )
                RETURNING r.id
            )
            SELECT c.request_id,c.object_id,c.object_key,
                   c.provider_version_id,c.size,c.digest,c.content_type,
                   c.attempt_count,c.lease_token
            FROM claimed c
            JOIN request_updates u ON u.id=c.request_id
            JOIN vervfy_b2.account_deletion_requests r ON r.id=c.request_id
            WHERE r.owner IN (
                '9db0e131461940ec9d3fc22654e13346',
                'e1e10fe3a5454774acfbc7d154ee1fb7',
                'eadfc3eb782a480c8c2365c73d5a2bda'
            );
        END
        $b2$
    """)
    op.execute("RESET ROLE")

    verified = bind.execute(sa.text("""
        SELECT
          pg_catalog.pg_get_userbyid(p.proowner),
          p.prosecdef,
          pg_catalog.has_function_privilege(
              :worker,
              'vervfy_b2.claim_account_deletion_items(integer,integer)',
              'EXECUTE'
          ),
          pg_catalog.has_function_privilege(
              'app_runtime',
              'vervfy_b2.claim_account_deletion_items(integer,integer)',
              'EXECUTE'
          )
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'vervfy_b2.claim_account_deletion_items(integer,integer)'
        )
    """), {"worker": WORKER}).one()
    if tuple(verified) != (OWNER, True, True, False):
        raise RuntimeError("0059 claim-function owner or ACL postflight failed")

    op.execute(f"SET LOCAL ROLE {OWNER}")
    final_inventory = bind.execute(sa.text("""
        SELECT count(*)::integer,
               count(*) FILTER (WHERE status='pending')::integer,
               count(*) FILTER (WHERE status='held')::integer,
               count(*) FILTER (WHERE status='done')::integer
        FROM vervfy_b2.account_deletion_items
    """)).one()
    op.execute("RESET ROLE")
    if tuple(final_inventory) != (97, 87, 10, 0):
        raise RuntimeError("0059 unexpectedly changed the deletion queue inventory")


def downgrade():
    raise RuntimeError(
        "0059 is forward-only; do not restore a narrower claim scope by downgrade"
    )
