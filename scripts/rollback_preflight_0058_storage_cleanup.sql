-- Recovery only when Alembic 0058 rolled back completely.
-- Run as the same DBA that executed preflight_0058, only at exact revision 0057.

BEGIN;

DO $guard$
DECLARE
    revision text;
BEGIN
    IF current_user <> 'postgres' THEN
        RAISE EXCEPTION '0058 prerequisite rollback requires postgres';
    END IF;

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

DO $verify$
BEGIN
    IF pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','public','CREATE'
    ) THEN
        RAISE EXCEPTION '0058 temporary grants remain after prerequisite rollback';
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
        RAISE EXCEPTION 'Persistent 0046 lifecycle-owner SET membership is missing';
    END IF;
END
$verify$;

COMMIT;
