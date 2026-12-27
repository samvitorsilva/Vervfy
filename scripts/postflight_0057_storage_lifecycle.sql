-- DBA-only postflight for Alembic 0057.
-- Run immediately after 0057 commits and before any later migration.

BEGIN;

DO $preflight$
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
       AND p.prosecdef
       AND (
          (p.proname IN ('queue_account_storage_cleanup',
                         'delete_account_recording_claims')
           AND p.pronargs=1
           AND p.proargtypes[0]='text'::regtype::oid)
          OR
          (p.proname='guard_account_storage_insert' AND p.pronargs=0)
       );
    IF routine_count <> 3 THEN
        RAISE EXCEPTION
            'Expected three lifecycle-owner SECURITY DEFINER routines; found %',
            routine_count;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger
        WHERE tgrelid='vervfy_storage.objects'::regclass
          AND tgname='storage_account_owner_insert_guard'
          AND NOT tgisinternal
          AND tgenabled <> 'D'
    ) OR pg_catalog.has_function_privilege(
        'vervfy_prod_migrator',
        'vervfy_storage.guard_account_storage_insert()','EXECUTE'
    ) THEN
        RAISE EXCEPTION
            'Storage insert guard is missing or migration EXECUTE privilege remains';
    END IF;
END
$preflight$;

REVOKE CREATE ON SCHEMA vervfy_storage
    FROM vervfy_storage_lifecycle_owner;
REVOKE USAGE ON SCHEMA vervfy_storage
    FROM vervfy_prod_migrator;
REVOKE TRIGGER ON TABLE vervfy_storage.objects
    FROM vervfy_prod_migrator;

DO $verify$
BEGIN
    IF pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR pg_catalog.has_schema_privilege(
        'vervfy_prod_migrator','vervfy_storage','USAGE'
    ) OR pg_catalog.has_table_privilege(
        'vervfy_prod_migrator','vervfy_storage.objects','TRIGGER'
    ) THEN
        RAISE EXCEPTION 'Temporary 0057 lifecycle privileges remain after postflight';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members
        WHERE roleid='vervfy_storage_lifecycle_owner'::regrole
          AND member='vervfy_prod_migrator'::regrole
          AND grantor='postgres'::regrole
          AND NOT admin_option AND NOT inherit_option AND set_option
    ) THEN
        RAISE EXCEPTION 'Persistent 0046 lifecycle-owner SET membership was altered';
    END IF;

    IF NOT pg_catalog.has_table_privilege(
        'vervfy_storage_lifecycle_owner',
        'vervfy_storage.recording_claims','DELETE'
    ) THEN
        RAISE EXCEPTION 'Lifecycle recording-claim DELETE privilege is missing';
    END IF;
END
$verify$;

COMMIT;
