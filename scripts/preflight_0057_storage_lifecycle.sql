-- DBA-only prerequisite for Alembic 0057.
-- Run only after the read-only production preflight confirms revision 0056.
BEGIN;

DO $$
DECLARE
    revision text;
    schema_owner text;
    claims_owner text;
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
    ) THEN
        RAISE EXCEPTION
            'Restricted vervfy_storage_lifecycle_owner role is missing or unsafe';
    END IF;

    SELECT pg_catalog.pg_get_userbyid(nspowner) INTO STRICT schema_owner
      FROM pg_catalog.pg_namespace WHERE nspname='vervfy_storage';
    SELECT pg_catalog.pg_get_userbyid(c.relowner) INTO STRICT claims_owner
      FROM pg_catalog.pg_class c
      JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
     WHERE n.nspname='vervfy_storage' AND c.relname='recording_claims'
       AND c.relkind='r';

    IF schema_owner IS NULL OR claims_owner IS NULL THEN
        RAISE EXCEPTION 'Storage lifecycle ownership could not be established';
    END IF;

    -- These GRANTs are executed by the DBA/schema and table owner. The
    -- restricted migration login is deliberately not granted membership.
    EXECUTE 'GRANT CREATE ON SCHEMA vervfy_storage '
         || 'TO vervfy_storage_lifecycle_owner';
    EXECUTE 'GRANT DELETE ON TABLE vervfy_storage.recording_claims '
         || 'TO vervfy_storage_lifecycle_owner';

    IF NOT pg_catalog.has_schema_privilege(
        'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
    ) OR NOT pg_catalog.has_table_privilege(
        'vervfy_storage_lifecycle_owner',
        'vervfy_storage.recording_claims','DELETE'
    ) THEN
        RAISE EXCEPTION 'Lifecycle prerequisite grants did not take effect';
    END IF;
END
$$;

COMMIT;
