-- Temporarily restrict B2 deletion claims to the two explicitly approved
-- orphan test-account owners. This is a scope guard, not a worker activation.
DO $preflight$
DECLARE
  v_gate boolean;
  v_requests integer;
  v_items integer;
  v_pending integer;
  v_held integer;
BEGIN
  SELECT enabled INTO STRICT v_gate
    FROM vervfy_b2.account_deletion_gate WHERE singleton;
  SELECT count(*) INTO v_requests FROM vervfy_b2.account_deletion_requests;
  SELECT count(*) INTO v_items FROM vervfy_b2.account_deletion_items;
  SELECT count(*) INTO v_pending FROM vervfy_b2.account_deletion_items WHERE status='pending';
  SELECT count(*) INTO v_held FROM vervfy_b2.account_deletion_items WHERE status='held';

  IF v_gate IS DISTINCT FROM false THEN
    RAISE EXCEPTION 'B2 deletion gate must remain closed during scope restriction';
  END IF;
  IF (v_requests,v_items,v_pending,v_held) IS DISTINCT FROM (2,90,85,5) THEN
    RAISE EXCEPTION 'B2 deletion outbox changed; refusing scope restriction';
  END IF;
  IF EXISTS (
    SELECT 1 FROM vervfy_b2.account_deletion_requests
    WHERE owner NOT IN (
      '9db0e131461940ec9d3fc22654e13346',
      'eadfc3eb782a480c8c2365c73d5a2bda'
    )
  ) THEN
    RAISE EXCEPTION 'Outbox contains an owner outside the approved cleanup scope';
  END IF;
  IF EXISTS (
    SELECT 1 FROM vervfy_b2.account_deletion_items i
    JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
    WHERE r.owner='b9bebd0b06e541d6889224e6e9fb88a6'
  ) THEN
    RAISE EXCEPTION 'Nate objects are present in the deletion outbox';
  END IF;
END
$preflight$;

SET LOCAL ROLE vervfy_b2_deletion_owner;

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
       SET status='held', updated_at=pg_catalog.clock_timestamp()
     WHERE r.owner IN (
         '9db0e131461940ec9d3fc22654e13346',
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
        JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
        WHERE r.owner IN (
            '9db0e131461940ec9d3fc22654e13346',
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
             'eadfc3eb782a480c8c2365c73d5a2bda'
           )
        RETURNING r.id
    )
    SELECT c.request_id,c.object_id,c.object_key,
           c.provider_version_id,c.size,c.digest,c.content_type,c.attempt_count,c.lease_token
    FROM claimed c
    JOIN request_updates u ON u.id=c.request_id
    JOIN vervfy_b2.account_deletion_requests r ON r.id=c.request_id
    WHERE r.owner IN (
      '9db0e131461940ec9d3fc22654e13346',
      'eadfc3eb782a480c8c2365c73d5a2bda'
    );
END
$b2$;

RESET ROLE;

DO $verify$
DECLARE
  v_gate boolean;
  v_owner text;
  v_definition text;
BEGIN
  SELECT enabled INTO STRICT v_gate
    FROM vervfy_b2.account_deletion_gate WHERE singleton;
  SELECT pg_catalog.pg_get_userbyid(p.proowner), pg_catalog.pg_get_functiondef(p.oid)
    INTO STRICT v_owner,v_definition
    FROM pg_catalog.pg_proc p
    JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
   WHERE n.nspname='vervfy_b2'
     AND p.proname='claim_account_deletion_items'
     AND pg_catalog.pg_get_function_identity_arguments(p.oid)='p_limit integer, p_lease_seconds integer';

  IF v_gate IS DISTINCT FROM false THEN
    RAISE EXCEPTION 'Scope restriction unexpectedly opened the B2 deletion gate';
  END IF;
  IF v_owner <> 'vervfy_b2_deletion_owner' THEN
    RAISE EXCEPTION 'B2 claim function ownership changed unexpectedly';
  END IF;
  IF position('9db0e131461940ec9d3fc22654e13346' in v_definition)=0
     OR position('eadfc3eb782a480c8c2365c73d5a2bda' in v_definition)=0 THEN
    RAISE EXCEPTION 'B2 claim function is missing the approved owner scope';
  END IF;
  IF position('b9bebd0b06e541d6889224e6e9fb88a6' in v_definition)>0 THEN
    RAISE EXCEPTION 'Nate owner unexpectedly appears in the claim function';
  END IF;
END
$verify$;
