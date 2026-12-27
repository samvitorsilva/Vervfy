-- Recovery only when Alembic 0058 rolled back completely.
-- Run as the same DBA that executed preflight_0058, only at exact revision 0057.

BEGIN;

DO $guard$
DECLARE
    revision text;
BEGIN
    SELECT version_num INTO STRICT revision FROM public.alembic_version;
    IF revision <> '0057_b2_account_deletion_outbox' THEN
        RAISE EXCEPTION '0058 prerequisite rollback requires exact revision 0057';
    END IF;

    IF to_regclass('vervfy_storage.cleanup_principals') IS NOT NULL
       OR to_regprocedure(
           'public.vervfy_storage_cleanup_access_token_hook(jsonb)'
       ) IS NOT NULL THEN
        RAISE EXCEPTION '0058 objects exist; do not use prerequisite rollback';
    END IF;

    IF (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton)
           IS DISTINCT FROM false
       OR (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton)
           IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Both physical cleanup gates must remain closed';
    END IF;
END
$guard$;

REVOKE CREATE ON SCHEMA vervfy_storage
    FROM vervfy_storage_lifecycle_owner;
REVOKE CREATE ON SCHEMA public
    FROM vervfy_storage_lifecycle_owner;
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
        RAISE EXCEPTION '0058 temporary grants remain after prerequisite rollback';
    END IF;
END
$verify$;

COMMIT;
