-- DBA-only prerequisites for Alembic 0057.
-- Run only after the read-only production preflight confirms revision 0056.

BEGIN;

DO $preflight$
DECLARE
    revision text;
BEGIN
    SELECT version_num INTO STRICT revision
      FROM public.alembic_version;
    IF revision <> '0056_managed_storage_cleanup_gate' THEN
        RAISE EXCEPTION
            'Refusing 0057 lifecycle preflight at revision %', revision;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE rolname='vervfy_storage_lifecycle_owner'
           AND NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
           AND NOT rolcreatedb AND NOT rolcreaterole
           AND NOT rolreplication AND NOT rolinherit
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE rolname='vervfy_prod_migrator'
           AND rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
           AND NOT rolcreatedb AND NOT rolcreaterole
           AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION
            'Restricted lifecycle owner or migration login is missing or unsafe';
    END IF;

    IF to_regnamespace('vervfy_storage') IS NULL
       OR to_regclass('vervfy_storage.recording_claims') IS NULL
       OR to_regclass('vervfy_storage.objects') IS NULL THEN
        RAISE EXCEPTION 'Storage lifecycle schema or required tables are missing';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members
        WHERE roleid='vervfy_storage_lifecycle_owner'::regrole
          AND member='vervfy_prod_migrator'::regrole
          AND grantor='postgres'::regrole
          AND NOT admin_option AND NOT inherit_option AND set_option
    ) THEN
        RAISE EXCEPTION
            '0057 requires the persistent 0046 lifecycle-owner SET membership';
    END IF;
END
$preflight$;

GRANT CREATE ON SCHEMA vervfy_storage TO vervfy_storage_lifecycle_owner;
GRANT DELETE ON TABLE vervfy_storage.recording_claims
    TO vervfy_storage_lifecycle_owner;
GRANT USAGE ON SCHEMA vervfy_storage TO vervfy_prod_migrator;
GRANT TRIGGER ON TABLE vervfy_storage.objects TO vervfy_prod_migrator;

DO $verify$
BEGIN
    IF NOT pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR NOT pg_catalog.has_table_privilege(
        'vervfy_storage_lifecycle_owner',
        'vervfy_storage.recording_claims','DELETE'
    ) OR NOT pg_catalog.has_schema_privilege(
        'vervfy_prod_migrator','vervfy_storage','USAGE'
    ) OR NOT pg_catalog.has_table_privilege(
        'vervfy_prod_migrator','vervfy_storage.objects','TRIGGER'
    ) OR NOT pg_catalog.pg_has_role(
        'vervfy_prod_migrator','vervfy_storage_lifecycle_owner','SET'
    ) THEN
        RAISE EXCEPTION 'One or more 0057 lifecycle prerequisites were not installed';
    END IF;
END
$verify$;

COMMIT;
