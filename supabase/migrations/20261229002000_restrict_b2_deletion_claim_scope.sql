-- Temporarily restrict B2 deletion claims to the two approved orphan owners.
-- The gate remains closed; this migration does not start the worker.
DO $preflight$
DECLARE
 v_gate boolean;
 v_requests integer;
 v_items integer;
 v_pending integer;
 v_held integer;
 v_done integer;
 v_a_pending integer;
 v_b_pending integer;
 v_c_pending integer;
 v_unpinned integer;
 v_held_unpinned integer;
 v_held_manual_review integer;
BEGIN
 SELECT enabled INTO STRICT v_gate
 FROM vervfy_b2.account_deletion_gate WHERE singleton;
 SELECT count(*) INTO v_requests FROM vervfy_b2.account_deletion_requests;
 SELECT count(*) INTO v_items FROM vervfy_b2.account_deletion_items;
 SELECT count(*) FILTER (WHERE status='pending'),
        count(*) FILTER (WHERE status='held'),
        count(*) FILTER (WHERE status='done')
 INTO v_pending,v_held,v_done
 FROM vervfy_b2.account_deletion_items;
 SELECT count(*) INTO v_a_pending
 FROM vervfy_b2.account_deletion_items i
 JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
 WHERE r.owner='9db0e131461940ec9d3fc22654e13346' AND i.status='pending';
 SELECT count(*) INTO v_b_pending
 FROM vervfy_b2.account_deletion_items i
 JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
 WHERE r.owner='e1e10fe3a5454774acfbc7d154ee1fb7' AND i.status='pending';
 SELECT count(*) INTO v_c_pending
 FROM vervfy_b2.account_deletion_items i
 JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
 WHERE r.owner='eadfc3eb782a480c8c2365c73d5a2bda' AND i.status='pending';
 SELECT count(*) INTO v_unpinned
 FROM vervfy_b2.account_deletion_items
 WHERE status='pending' AND provider_version_id IS NULL;
 SELECT count(*) FILTER (
          WHERE source_state='held' AND provider_version_id IS NULL
        ),
        count(*) FILTER (
          WHERE source_state='ready' AND failure_code='manual_review'
        )
 INTO v_held_unpinned,v_held_manual_review
 FROM vervfy_b2.account_deletion_items WHERE status='held';

 -- Preserve the already-open gate; this migration does not toggle it.
 IF v_gate IS DISTINCT FROM true THEN
   RAISE EXCEPTION 'B2 deletion gate state changed; expected already-open gate';
 END IF;
 IF (v_requests,v_items,v_pending,v_held,v_done)
    IS DISTINCT FROM (3,97,79,18,0) THEN
   RAISE EXCEPTION 'B2 deletion inventory changed; refusing scope update';
 END IF;
 IF (v_a_pending,v_b_pending,v_c_pending)
    IS DISTINCT FROM (63,7,9) THEN
   RAISE EXCEPTION 'Approved A/B/C pending inventory changed';
 END IF;
 IF v_unpinned<>0 THEN
   RAISE EXCEPTION 'A pending deletion item lacks its pinned provider version';
 END IF;
 IF (v_held_unpinned,v_held_manual_review) IS DISTINCT FROM (5,13) THEN
   RAISE EXCEPTION 'Held-item inventory changed; refusing scope update';
 END IF;
 IF EXISTS (
   SELECT 1 FROM vervfy_b2.account_deletion_requests
   WHERE owner NOT IN (
     '9db0e131461940ec9d3fc22654e13346',
     'e1e10fe3a5454774acfbc7d154ee1fb7',
     'eadfc3eb782a480c8c2365c73d5a2bda'
   )
 ) THEN
   RAISE EXCEPTION 'Unexpected owner in deletion outbox';
 END IF;
 IF EXISTS (
   SELECT 1 FROM vervfy_b2.account_deletion_items i
   JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
   WHERE r.owner='b9bebd0b06e541d6889224e6e9fb88a6'
 ) THEN
   RAISE EXCEPTION 'Protected account items found in deletion outbox';
 END IF;
END $preflight$;

SET LOCAL ROLE vervfy_prod_migrator;
GRANT CREATE ON SCHEMA vervfy_b2 TO vervfy_b2_deletion_owner;
RESET ROLE;

SET LOCAL ROLE vervfy_b2_deletion_owner;
CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items(
 p_limit integer,p_lease_seconds integer
) RETURNS TABLE(request_id uuid,object_id uuid,object_key text,provider_version_id text,size bigint,digest text,content_type text,attempt_count smallint,lease_token uuid)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $b2$
DECLARE gate_enabled boolean;
BEGIN
 IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50 OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 900 THEN
  RAISE EXCEPTION 'Invalid B2 deletion lease request' USING ERRCODE='22023';
 END IF;
 SELECT enabled INTO STRICT gate_enabled FROM vervfy_b2.account_deletion_gate WHERE singleton;
 IF NOT gate_enabled THEN RAISE EXCEPTION 'B2 account deletion is disabled' USING ERRCODE='55000'; END IF;
 UPDATE vervfy_b2.account_deletion_items i SET status='held',lease_token=NULL,lease_expires_at=NULL,failure_code='manual_review',updated_at=pg_catalog.clock_timestamp()
 WHERE i.request_id IN (SELECT r.id FROM vervfy_b2.account_deletion_requests r WHERE r.owner IN ('9db0e131461940ec9d3fc22654e13346','eadfc3eb782a480c8c2365c73d5a2bda'))
 AND i.attempt_count>=100 AND (i.status IN ('pending','retry') OR (i.status IN ('leased','deleting','verifying') AND i.lease_expires_at<=pg_catalog.clock_timestamp()));
 UPDATE vervfy_b2.account_deletion_requests r SET status='held',updated_at=pg_catalog.clock_timestamp()
 WHERE r.owner IN ('9db0e131461940ec9d3fc22654e13346','eadfc3eb782a480c8c2365c73d5a2bda')
 AND r.id IN (SELECT DISTINCT i.request_id FROM vervfy_b2.account_deletion_items i WHERE i.status='held' AND i.failure_code='manual_review');
 RETURN QUERY
 WITH candidates AS (
  SELECT i.request_id,i.object_id FROM vervfy_b2.account_deletion_items i
  JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
  WHERE r.owner IN ('9db0e131461940ec9d3fc22654e13346','eadfc3eb782a480c8c2365c73d5a2bda')
  AND i.source_state='ready' AND i.attempt_count<100
  AND ((i.status IN ('pending','retry') AND i.next_attempt_at<=pg_catalog.clock_timestamp())
    OR (i.status IN ('leased','deleting','verifying') AND i.lease_expires_at<=pg_catalog.clock_timestamp()))
  ORDER BY i.next_attempt_at,i.created_at LIMIT p_limit FOR UPDATE OF i SKIP LOCKED
 ), claimed AS (
  UPDATE vervfy_b2.account_deletion_items i SET status='leased',lease_token=pg_catalog.gen_random_uuid(),
   lease_expires_at=pg_catalog.clock_timestamp()+pg_catalog.make_interval(secs=>p_lease_seconds),
   attempt_count=i.attempt_count+1,last_attempt_at=pg_catalog.clock_timestamp(),
   failure_code=CASE WHEN i.status IN ('leased','deleting','verifying') THEN 'lease_expired' ELSE i.failure_code END,
   updated_at=pg_catalog.clock_timestamp()
  FROM candidates c WHERE i.request_id=c.request_id AND i.object_id=c.object_id RETURNING i.*
 ), request_updates AS (
  UPDATE vervfy_b2.account_deletion_requests r SET status='processing',updated_at=pg_catalog.clock_timestamp()
  WHERE r.id IN (SELECT DISTINCT c.request_id FROM claimed c)
  AND r.owner IN ('9db0e131461940ec9d3fc22654e13346','eadfc3eb782a480c8c2365c73d5a2bda')
  RETURNING r.id
 )
 SELECT c.request_id,c.object_id,c.object_key,c.provider_version_id,c.size,c.digest,c.content_type,c.attempt_count,c.lease_token
 FROM claimed c JOIN request_updates u ON u.id=c.request_id
 JOIN vervfy_b2.account_deletion_requests r ON r.id=c.request_id
 WHERE r.owner IN ('9db0e131461940ec9d3fc22654e13346','eadfc3eb782a480c8c2365c73d5a2bda');
END $b2$;

RESET ROLE;

SET LOCAL ROLE vervfy_prod_migrator;
REVOKE CREATE ON SCHEMA vervfy_b2 FROM vervfy_b2_deletion_owner;
RESET ROLE;

DO $verify$
DECLARE
 v_gate boolean;
 v_owner text;
 v_security_definer boolean;
 v_worker_execute boolean;
 v_runtime_execute boolean;
 v_definition text;
 v_a_occurrences integer;
 v_c_occurrences integer;
BEGIN
 SELECT enabled INTO STRICT v_gate
 FROM vervfy_b2.account_deletion_gate WHERE singleton;
 SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,
        pg_catalog.has_function_privilege(
          'b2_deletion_worker',
          'vervfy_b2.claim_account_deletion_items(integer,integer)',
          'EXECUTE'
        ),
        pg_catalog.has_function_privilege(
          'app_runtime',
          'vervfy_b2.claim_account_deletion_items(integer,integer)',
          'EXECUTE'
        ),
        pg_catalog.pg_get_functiondef(p.oid)
 INTO STRICT v_owner,v_security_definer,v_worker_execute,v_runtime_execute,v_definition
 FROM pg_catalog.pg_proc p
 JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='vervfy_b2'
   AND p.proname='claim_account_deletion_items'
   AND pg_catalog.pg_get_function_identity_arguments(p.oid)
       ='p_limit integer, p_lease_seconds integer';

 IF v_gate IS DISTINCT FROM true THEN
   RAISE EXCEPTION 'Deletion gate changed unexpectedly';
 END IF;
 IF (v_owner,v_security_definer,v_worker_execute,v_runtime_execute)
    IS DISTINCT FROM ('vervfy_b2_deletion_owner',true,true,false) THEN
   RAISE EXCEPTION 'Claim function owner, security mode, or ACL changed';
 END IF;
 v_a_occurrences :=
   (length(v_definition)-length(replace(
     v_definition,'9db0e131461940ec9d3fc22654e13346',''
   ))) / length('9db0e131461940ec9d3fc22654e13346');
 v_c_occurrences :=
   (length(v_definition)-length(replace(
     v_definition,'eadfc3eb782a480c8c2365c73d5a2bda',''
   ))) / length('eadfc3eb782a480c8c2365c73d5a2bda');
 IF v_a_occurrences<>4 OR v_c_occurrences<>4 THEN
   RAISE EXCEPTION 'Claim function does not contain exactly four A/C scope filters';
 END IF;
 IF position('e1e10fe3a5454774acfbc7d154ee1fb7' in v_definition)>0 THEN
   RAISE EXCEPTION 'Excluded request B remains in claim function';
 END IF;
 IF position('b9bebd0b06e541d6889224e6e9fb88a6' in v_definition)>0 THEN
   RAISE EXCEPTION 'Protected account appears in claim function';
 END IF;
END $verify$;