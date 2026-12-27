-- Recovery only when the 0057 migration rolled back completely.
-- Run as the same DBA that executed preflight_0057, only at exact revision 0056.

BEGIN;

DO $guard$
DECLARE
    revision text;
BEGIN
    SELECT version_num INTO STRICT revision FROM public.alembic_version;
    IF revision <> '0056_managed_storage_cleanup_gate' THEN
        RAISE EXCEPTION '0057 prerequisite rollback requires exact revision 0056';
    END IF;

    IF to_regclass('vervfy_b2.account_deletion_gate') IS NOT NULL
       OR to_regprocedure('vervfy_storage.queue_account_storage_cleanup(text)') IS NOT NULL
       OR to_regprocedure('vervfy_storage.delete_account_recording_claims(text)') IS NOT NULL
       OR to_regprocedure('vervfy_storage.guard_account_storage_insert()') IS NOT NULL
       OR EXISTS (
           SELECT 1 FROM pg_catalog.pg_trigger
           WHERE tgrelid='vervfy_storage.objects'::regclass
             AND tgname='storage_account_owner_insert_guard'
             AND NOT tgisinternal
       ) THEN
        RAISE EXCEPTION '0057 objects exist; do not use prerequisite rollback';
    END IF;
END
$guard$;

REVOKE CREATE ON SCHEMA vervfy_storage
    FROM vervfy_storage_lifecycle_owner;
REVOKE DELETE ON TABLE vervfy_storage.recording_claims
    FROM vervfy_storage_lifecycle_owner;
REVOKE USAGE ON SCHEMA vervfy_storage
    FROM vervfy_prod_migrator;
REVOKE TRIGGER ON TABLE vervfy_storage.objects
    FROM vervfy_prod_migrator;

DO $verify$
BEGIN
    IF pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR pg_catalog.has_table_privilege(
        'vervfy_storage_lifecycle_owner',
        'vervfy_storage.recording_claims','DELETE'
    ) OR pg_catalog.has_schema_privilege(
        'vervfy_prod_migrator','vervfy_storage','USAGE'
    ) OR pg_catalog.has_table_privilege(
        'vervfy_prod_migrator','vervfy_storage.objects','TRIGGER'
    ) THEN
        RAISE EXCEPTION '0057 temporary grants remain after prerequisite rollback';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members
        WHERE roleid='vervfy_storage_lifecycle_owner'::regrole
          AND member='vervfy_prod_migrator'::regrole
          AND grantor='postgres'::regrole
          AND NOT admin_option AND NOT inherit_option AND set_option
    ) THEN
        RAISE EXCEPTION 'Persistent 0046 lifecycle-owner SET membership is missing';
    END IF;
END
$verify$;

COMMIT;
