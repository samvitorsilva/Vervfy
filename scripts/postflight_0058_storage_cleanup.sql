-- Remove the temporary 0058 DDL privileges after the Alembic
-- migration has committed and its production runner postflight has passed.

BEGIN;

DO $preflight$
DECLARE
    revision text[];
BEGIN
    IF current_user <> 'supabase_admin' THEN
        RAISE EXCEPTION '0058 DDL postflight requires supabase_admin';
    END IF;

    SELECT array_agg(version_num ORDER BY version_num)
      INTO revision
      FROM public.alembic_version;
    IF revision IS DISTINCT FROM ARRAY['0058_storage_cleanup_api_permissions']::text[] THEN
        RAISE EXCEPTION '0058 DDL postflight requires exact Alembic revision 0058';
    END IF;

    IF (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton)
           IS DISTINCT FROM false
       OR (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton)
           IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Both physical cleanup gates must remain closed';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'public.vervfy_storage_cleanup_access_token_hook(jsonb)'
        )
          AND pg_catalog.pg_get_userbyid(p.proowner)='vervfy_storage_lifecycle_owner'
          AND p.prosecdef
    ) OR NOT pg_catalog.has_function_privilege(
        'supabase_auth_admin',
        'public.vervfy_storage_cleanup_access_token_hook(jsonb)','EXECUTE'
    ) OR pg_catalog.has_function_privilege(
        'authenticated',
        'public.vervfy_storage_cleanup_access_token_hook(jsonb)','EXECUTE'
    ) THEN
        RAISE EXCEPTION '0058 Auth hook ownership or EXECUTE grants are incorrect';
    END IF;

    IF NOT pg_catalog.has_schema_privilege(
        'supabase_auth_admin','public','USAGE'
    ) THEN
        RAISE EXCEPTION 'Supabase Auth cannot resolve the custom access-token hook';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        'vervfy_prod_migrator','vervfy_storage_lifecycle_owner','SET'
    ) THEN
        RAISE EXCEPTION 'Temporary lifecycle SET ROLE membership is missing';
    END IF;
END
$preflight$;

REVOKE CREATE ON SCHEMA vervfy_storage FROM vervfy_storage_lifecycle_owner;
REVOKE CREATE ON SCHEMA public FROM vervfy_storage_lifecycle_owner;
REVOKE vervfy_storage_lifecycle_owner FROM vervfy_prod_migrator;

DO $verify$
BEGIN
    IF pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','public','CREATE'
    ) OR pg_catalog.pg_has_role(
        'vervfy_prod_migrator','vervfy_storage_lifecycle_owner','SET'
    ) THEN
        RAISE EXCEPTION '0058 temporary lifecycle CREATE/membership grants remain';
    END IF;
END
$verify$;

COMMIT;
