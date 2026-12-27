-- DBA-only postflight for Alembic 0057.
-- Run immediately after 0057 commits and before any later migration.
BEGIN;

DO $$
DECLARE
    revision text;
    gate_enabled boolean;
    routine_count integer;
BEGIN
    SELECT version_num INTO STRICT revision
      FROM public.alembic_version;
    IF revision <> '0057_b2_account_deletion_outbox' THEN
        RAISE EXCEPTION
            'Refusing 0057 lifecycle postflight at revision %', revision;
    END IF;

    SELECT enabled INTO STRICT gate_enabled
      FROM vervfy_b2.account_deletion_gate WHERE singleton;
    IF gate_enabled IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'B2 account-deletion gate is not closed';
    END IF;

    SELECT count(*) INTO routine_count
      FROM pg_catalog.pg_proc p
      JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
      JOIN pg_catalog.pg_roles r ON r.oid=p.proowner
     WHERE n.nspname='vervfy_storage'
       AND r.rolname='vervfy_storage_lifecycle_owner'
       AND (
          (p.proname='queue_account_storage_cleanup'
           AND pg_catalog.pg_get_function_identity_arguments(p.oid)='p_owner text')
          OR
          (p.proname='delete_account_recording_claims'
           AND pg_catalog.pg_get_function_identity_arguments(p.oid)='p_owner text')
          OR
          (p.proname='guard_account_storage_insert'
           AND pg_catalog.pg_get_function_identity_arguments(p.oid)='')
       );
    IF routine_count <> 3 THEN
        RAISE EXCEPTION
            'Expected three lifecycle-owner SECURITY DEFINER routines; found %',
            routine_count;
    END IF;

    EXECUTE 'REVOKE CREATE ON SCHEMA vervfy_storage '
         || 'FROM vervfy_storage_lifecycle_owner';

    IF pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) THEN
        RAISE EXCEPTION 'Temporary lifecycle schema CREATE was not revoked';
    END IF;
    IF NOT pg_catalog.has_table_privilege(
        'vervfy_storage_lifecycle_owner',
        'vervfy_storage.recording_claims','DELETE'
    ) THEN
        RAISE EXCEPTION 'Lifecycle recording-claim DELETE privilege is missing';
    END IF;
END
$$;

COMMIT;
