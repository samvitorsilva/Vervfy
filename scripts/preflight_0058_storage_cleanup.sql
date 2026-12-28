-- Temporary DDL privileges for Alembic 0058.
-- Run only as postgres after the tracked Storage API migration and
-- immediately before the exact 0057 -> 0058 Alembic upgrade.

BEGIN;

DO $preflight$
DECLARE
    revision text[];
BEGIN
    IF current_user <> 'postgres' THEN
        RAISE EXCEPTION '0058 DDL preflight requires postgres';
    END IF;

    SELECT array_agg(version_num ORDER BY version_num)
      INTO revision
      FROM public.alembic_version;
    IF revision IS DISTINCT FROM ARRAY['0057_b2_account_deletion_outbox']::text[] THEN
        RAISE EXCEPTION '0058 DDL preflight requires exact Alembic revision 0057';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname='vervfy_storage_lifecycle_owner'
          AND NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
          AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname='vervfy_prod_migrator'
          AND rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
          AND NOT rolcreatedb AND NOT rolcreaterole
          AND NOT rolreplication AND NOT rolinherit
    ) THEN
        RAISE EXCEPTION 'Restricted lifecycle owner or migration login role is missing or unsafe';
    END IF;

    IF to_regnamespace('vervfy_storage') IS NULL
       OR to_regnamespace('public') IS NULL
       OR to_regclass('vervfy_storage.cleanup_gate') IS NULL
       OR to_regclass('vervfy_b2.account_deletion_gate') IS NULL THEN
        RAISE EXCEPTION '0058 DDL preflight found missing Vervfy cleanup objects';
    END IF;

    IF (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton)
           IS DISTINCT FROM false
       OR (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton)
           IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Both physical cleanup gates must remain closed';
    END IF;

    IF NOT pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','USAGE'
    ) OR NOT pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','public','USAGE'
    ) THEN
        RAISE EXCEPTION 'Lifecycle owner is missing required schema USAGE';
    END IF;

    IF pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','public','CREATE'
    ) THEN
        RAISE EXCEPTION 'Temporary CREATE already exists; inspect before proceeding';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        current_user,'vervfy_storage_lifecycle_owner','SET'
    ) THEN
        RAISE EXCEPTION 'Postgres cannot SET ROLE to the lifecycle owner';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members
        WHERE roleid='vervfy_storage_lifecycle_owner'::regrole
          AND member='vervfy_prod_migrator'::regrole
          AND grantor='postgres'::regrole
          AND NOT admin_option AND NOT inherit_option AND set_option
    ) THEN
        RAISE EXCEPTION
            '0058 requires the persistent 0046 lifecycle-owner SET membership';
    END IF;

    IF NOT pg_catalog.has_schema_privilege(
        'supabase_auth_admin','public','USAGE'
    ) THEN
        RAISE EXCEPTION 'Supabase Auth is missing public schema USAGE';
    END IF;
END
$preflight$;

GRANT CREATE ON SCHEMA vervfy_storage TO vervfy_storage_lifecycle_owner;
GRANT CREATE ON SCHEMA public TO vervfy_storage_lifecycle_owner;

DO $verify$
BEGIN
    IF NOT pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR NOT pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','public','CREATE'
    ) OR NOT pg_catalog.pg_has_role(
        'vervfy_prod_migrator','vervfy_storage_lifecycle_owner','SET'
    ) THEN
        RAISE EXCEPTION '0058 temporary lifecycle CREATE/membership grants were not installed';
    END IF;
END
$verify$;

COMMIT;
