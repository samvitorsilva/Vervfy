-- Stage already-orphaned test-account B2 objects for exact-version cleanup.
-- This migration only creates deletion outbox rows. It never opens the B2
-- deletion gate and never calls the physical-storage worker.

DO $preflight$
DECLARE
    v_owner record;
    v_total integer;
    v_ready integer;
    v_held integer;
BEGIN
    IF session_user <> 'postgres' OR current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Orphan staging must run from the project postgres migration session';
    END IF;
    IF NOT pg_catalog.pg_has_role(session_user, 'vervfy_b2_deletion_owner', 'SET') THEN
        RAISE EXCEPTION 'Migration session cannot assume the restricted B2 deletion owner';
    END IF;
    IF (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton) IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'B2 deletion gate must remain closed';
    END IF;
    IF (SELECT count(*) FROM vervfy_b2.account_deletion_requests) <> 0
       OR (SELECT count(*) FROM vervfy_b2.account_deletion_items) <> 0 THEN
        RAISE EXCEPTION 'Deletion outbox is not empty; refusing one-time orphan staging';
    END IF;

    FOR v_owner IN
        SELECT * FROM (VALUES
            ('9db0e131461940ec9d3fc22654e13346'::text, 81, 76, 5),
            ('eadfc3eb782a480c8c2365c73d5a2bda'::text, 9, 9, 0)
        ) AS expected(owner, total_count, ready_count, held_count)
    LOOP
        IF EXISTS (SELECT 1 FROM public.users u WHERE u.id::text = v_owner.owner) THEN
            RAISE EXCEPTION 'Target owner still has a current user row';
        END IF;

        SELECT count(*)::integer,
               count(*) FILTER (WHERE state='ready')::integer,
               count(*) FILTER (WHERE state='held')::integer
          INTO v_total, v_ready, v_held
          FROM vervfy_b2.objects
         WHERE owner = v_owner.owner;

        IF (v_total, v_ready, v_held) IS DISTINCT FROM
           (v_owner.total_count, v_owner.ready_count, v_owner.held_count) THEN
            RAISE EXCEPTION 'Target owner inventory changed; refusing staging';
        END IF;

        IF (SELECT count(*) FROM vervfy_b2.objects
             WHERE owner=v_owner.owner AND state='ready'
               AND (version IS NULL OR version='null')) <> 0 THEN
            RAISE EXCEPTION 'A ready object has no pinned provider version';
        END IF;

        IF EXISTS (
            SELECT 1 FROM vervfy_b2.track_objects t
             WHERE t.owner=v_owner.owner
               AND NOT EXISTS (
                   SELECT 1 FROM vervfy_b2.objects o
                    WHERE o.owner=t.owner AND o.id=t.object_id
               )
        ) OR EXISTS (
            SELECT 1 FROM vervfy_b2.artwork_objects a
             WHERE a.owner=v_owner.owner AND a.object_id IS NOT NULL
               AND NOT EXISTS (
                   SELECT 1 FROM vervfy_b2.objects o
                    WHERE o.owner=a.owner AND o.id=a.object_id
               )
        ) THEN
            RAISE EXCEPTION 'Target owner ledger references are inconsistent';
        END IF;
    END LOOP;

    IF (SELECT count(*) FROM vervfy_b2.objects
         WHERE owner='b9bebd0b06e541d6889224e6e9fb88a6') <> 143 THEN
        RAISE EXCEPTION 'Nate inventory changed; refusing staging';
    END IF;
END
$preflight$;

-- Freeze the exact, preflighted object metadata in this transaction. The
-- restricted deletion owner cannot read the main object ledger; it receives
-- SELECT only on this temporary, transaction-scoped manifest.
CREATE TEMP TABLE b2_orphan_stage_manifest ON COMMIT DROP AS
SELECT owner, id AS object_id, version AS provider_version_id, size, digest,
       content_type, state AS source_state
  FROM vervfy_b2.objects
 WHERE owner IN (
     '9db0e131461940ec9d3fc22654e13346',
     'eadfc3eb782a480c8c2365c73d5a2bda'
 );

GRANT SELECT ON TABLE pg_temp.b2_orphan_stage_manifest TO vervfy_b2_deletion_owner;

DO $grant_temp_schema$
DECLARE
    v_temp_schema name;
BEGIN
    SELECT nspname INTO STRICT v_temp_schema
      FROM pg_catalog.pg_namespace
     WHERE oid=pg_catalog.pg_my_temp_schema();
    EXECUTE pg_catalog.format(
        'GRANT USAGE ON SCHEMA %I TO vervfy_b2_deletion_owner',
        v_temp_schema
    );
END
$grant_temp_schema$;

SET LOCAL ROLE vervfy_b2_deletion_owner;

DO $stage$
DECLARE
    v_owner record;
    v_request_id uuid;
BEGIN
    FOR v_owner IN
        SELECT DISTINCT owner
          FROM pg_temp.b2_orphan_stage_manifest
         ORDER BY owner
    LOOP
        PERFORM pg_catalog.pg_advisory_xact_lock(
            pg_catalog.hashtextextended(v_owner.owner, 94855734117977)
        );

        INSERT INTO vervfy_b2.account_deletion_requests(owner)
        VALUES (v_owner.owner)
        RETURNING id INTO v_request_id;

        INSERT INTO vervfy_b2.account_deletion_items(
            request_id, object_id, object_key, provider_version_id, size, digest,
            content_type, source_state, status
        )
        SELECT v_request_id, m.object_id, 'media/' || m.object_id::text,
               m.provider_version_id, m.size, m.digest, m.content_type,
               m.source_state,
               CASE WHEN m.source_state='ready' THEN 'pending' ELSE 'held' END
          FROM pg_temp.b2_orphan_stage_manifest m
         WHERE m.owner=v_owner.owner;

        PERFORM vervfy_b2.refresh_account_deletion_request(v_request_id);
    END LOOP;
END
$stage$;

RESET ROLE;

DO $verify$
BEGIN
    IF (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton) IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'B2 deletion gate unexpectedly opened';
    END IF;
    IF (SELECT count(*) FROM vervfy_b2.account_deletion_requests) <> 2
       OR (SELECT count(*) FROM vervfy_b2.account_deletion_items) <> 90 THEN
        RAISE EXCEPTION 'Staged deletion outbox totals do not match the approved scope';
    END IF;
    IF (SELECT count(*) FROM vervfy_b2.account_deletion_items WHERE status='pending') <> 85
       OR (SELECT count(*) FROM vervfy_b2.account_deletion_items WHERE status='held') <> 5
       OR (SELECT count(*) FROM vervfy_b2.account_deletion_items
            WHERE status NOT IN ('pending','held')) <> 0 THEN
        RAISE EXCEPTION 'Staged item states do not match the approved scope';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM vervfy_b2.account_deletion_requests r
         WHERE r.owner NOT IN (
             '9db0e131461940ec9d3fc22654e13346',
             'eadfc3eb782a480c8c2365c73d5a2bda'
         )
    ) THEN
        RAISE EXCEPTION 'An unapproved owner entered the deletion outbox';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM vervfy_b2.account_deletion_items i
          JOIN vervfy_b2.account_deletion_requests r ON r.id=i.request_id
         WHERE r.owner='b9bebd0b06e541d6889224e6e9fb88a6'
    ) THEN
        RAISE EXCEPTION 'Nate object entered the deletion outbox';
    END IF;
    IF EXISTS (
        SELECT 1 FROM vervfy_b2.account_deletion_requests
         WHERE owner='234a7b416110451f9152313f4a08a9b3'
    ) THEN
        RAISE EXCEPTION 'Current tay account entered the deletion outbox';
    END IF;
END
$verify$;
