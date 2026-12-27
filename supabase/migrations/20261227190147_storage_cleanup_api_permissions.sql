-- Scoped Supabase Storage permissions for the managed cleanup worker.
-- Apply only after Alembic 0057_b2_account_deletion_outbox is installed.
-- This migration grants no bucket-wide read/write access and never edits storage.objects rows.

DO $preflight$
BEGIN
    IF current_user <> 'supabase_admin' THEN
        RAISE EXCEPTION 'Storage cleanup permissions require the Supabase admin migration role';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname='storage_cleanup_worker'
          AND NOT rolsuper AND NOT rolbypassrls
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname='vervfy_storage_lifecycle_owner'
          AND NOT rolsuper AND NOT rolbypassrls
    ) THEN
        RAISE EXCEPTION 'Restricted cleanup roles are missing or over-privileged';
    END IF;
    IF NOT pg_catalog.pg_has_role(current_user,'vervfy_storage_lifecycle_owner','SET') THEN
        RAISE EXCEPTION 'Supabase admin cannot assume the lifecycle owner role';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class
        WHERE oid='storage.objects'::regclass AND relrowsecurity
    ) THEN
        RAISE EXCEPTION 'Storage object RLS must be enabled';
    END IF;
    IF to_regclass('vervfy_storage.cleanup_jobs') IS NULL
       OR to_regclass('vervfy_storage.cleanup_gate') IS NULL
       OR to_regclass('vervfy_storage.namespaces') IS NULL
       OR to_regclass('vervfy_storage.objects') IS NULL
       OR to_regclass('vervfy_b2.account_deletion_gate') IS NULL THEN
        RAISE EXCEPTION 'Apply Vervfy Alembic cleanup migrations before Storage permissions';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_policies
        WHERE schemaname='storage' AND tablename='objects'
          AND policyname IN (
            'storage_cleanup_worker_select_managed',
            'storage_cleanup_worker_delete_managed'
          )
    ) THEN
        RAISE EXCEPTION 'Cleanup Storage policy names already exist; inspect before migration';
    END IF;
    IF to_regprocedure('public.vervfy_storage_cleanup_object_delete_allowed(text,text)') IS NOT NULL THEN
        RAISE EXCEPTION 'Cleanup Storage authorization helper already exists; inspect before migration';
    END IF;
END
$preflight$;

GRANT USAGE ON SCHEMA storage TO vervfy_storage_lifecycle_owner, storage_cleanup_worker;
GRANT USAGE ON SCHEMA public TO storage_cleanup_worker, supabase_storage_admin;
-- The Storage helper functions retain their existing PUBLIC EXECUTE grants.
-- Only schema USAGE is added; the cleanup roles receive no extra Storage helpers.
GRANT CREATE ON SCHEMA public TO vervfy_storage_lifecycle_owner;
SET ROLE vervfy_storage_lifecycle_owner;

CREATE FUNCTION public.vervfy_storage_cleanup_object_delete_allowed(
    p_bucket_id text,
    p_name text
) RETURNS boolean
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path=pg_catalog,pg_temp
AS $cleanup$
DECLARE
    claims jsonb;
BEGIN
    -- Storage API connections use authenticator as session_user and set the
    -- JWT role in request.jwt.claims. Direct SQL logins cannot impersonate this.
    IF session_user <> 'authenticator' THEN
        RETURN false;
    END IF;

    claims := NULLIF(current_setting('request.jwt.claims', true), '')::jsonb;
    IF claims IS NULL
       OR claims->>'role' IS DISTINCT FROM 'storage_cleanup_worker'
       OR COALESCE((claims->>'exp')::bigint, 0)
            <= EXTRACT(EPOCH FROM statement_timestamp())::bigint THEN
        RETURN false;
    END IF;

    -- The SELECT privilege is used by both delete_many and object-info HEAD.
    -- It must never authorize listing, downloading, signing, or other actions.
    IF NOT storage.allow_any_operation(ARRAY[
        'object.delete_many',
        'object.get_authenticated_info'
    ]::text[]) THEN
        RETURN false;
    END IF;

    IF p_bucket_id IS DISTINCT FROM 'songs' OR p_name IS NULL THEN
        RETURN false;
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM vervfy_storage.objects AS o
        JOIN vervfy_storage.cleanup_jobs AS j
          ON j.object_id=o.id
        JOIN vervfy_storage.namespaces AS n
          ON n.id=o.namespace_id
        WHERE o.namespace_id=1
          AND n.id=1
          AND n.namespace_id='31daf7cc-8563-411f-94c7-944d607d1ef1'::uuid
          AND n.environment='production'
          AND n.endpoint='https://llxmskxxchpmeavorusj.supabase.co'
          AND n.bucket=p_bucket_id
          AND n.provider_id='supabase'
          AND o.provider_id='supabase'
          AND o.path=p_name
          AND o.classification='managed'
          AND o.upload_verified IS TRUE
          AND o.state='deleting'
          AND j.state='claimed'
          AND j.claim_token IS NOT NULL
          AND j.lease_until > statement_timestamp()
          AND o.path ~ (
              '^v2/' || n.namespace_id::text ||
              '/[A-Za-z0-9_-]{1,32}/' ||
              '(audio|track-cover|album-cover|artist-photo|staged-audio)/' ||
              '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-' ||
              '[0-9a-f]{12}\.[a-z0-9]{1,5}$'
          )
    );
END
$cleanup$;

REVOKE ALL ON FUNCTION public.vervfy_storage_cleanup_object_delete_allowed(text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.vervfy_storage_cleanup_object_delete_allowed(text,text)
    TO storage_cleanup_worker, supabase_storage_admin;

RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM vervfy_storage_lifecycle_owner;

-- The API role may assume the restricted role only for this request. It does
-- not inherit its privileges for ordinary API work.
GRANT storage_cleanup_worker TO authenticator
    WITH INHERIT FALSE, SET TRUE;

GRANT USAGE ON SCHEMA storage TO storage_cleanup_worker;
GRANT SELECT, DELETE ON TABLE storage.objects TO storage_cleanup_worker;

-- Create the policies as the Storage table owner, not as the application role.
SET ROLE supabase_storage_admin;

CREATE POLICY storage_cleanup_worker_select_managed
ON storage.objects
FOR SELECT
TO storage_cleanup_worker
USING (
    bucket_id='songs'
    AND storage.allow_any_operation(ARRAY[
        'object.delete_many',
        'object.get_authenticated_info'
    ]::text[])
    AND public.vervfy_storage_cleanup_object_delete_allowed(bucket_id,name)
);

CREATE POLICY storage_cleanup_worker_delete_managed
ON storage.objects
FOR DELETE
TO storage_cleanup_worker
USING (
    bucket_id='songs'
    AND storage.allow_only_operation('object.delete_many')
    AND public.vervfy_storage_cleanup_object_delete_allowed(bucket_id,name)
);

RESET ROLE;

DO $verify$
DECLARE
    worker_role pg_catalog.pg_roles%ROWTYPE;
    policy_count integer;
BEGIN
    SELECT * INTO STRICT worker_role
    FROM pg_catalog.pg_roles WHERE rolname='storage_cleanup_worker';

    IF worker_role.rolsuper OR worker_role.rolbypassrls THEN
        RAISE EXCEPTION 'Cleanup worker must not bypass RLS';
    END IF;
    IF NOT pg_catalog.pg_has_role('authenticator','storage_cleanup_worker','SET') THEN
        RAISE EXCEPTION 'Supabase authenticator cannot assume the cleanup role';
    END IF;
    IF NOT has_schema_privilege('storage_cleanup_worker','storage','USAGE')
       OR NOT has_table_privilege('storage_cleanup_worker','storage.objects','SELECT')
       OR NOT has_table_privilege('storage_cleanup_worker','storage.objects','DELETE')
       OR has_table_privilege('storage_cleanup_worker','storage.objects','INSERT')
       OR has_table_privilege('storage_cleanup_worker','storage.objects','UPDATE')
       OR has_table_privilege('storage_cleanup_worker','storage.objects','TRUNCATE') THEN
        RAISE EXCEPTION 'Storage cleanup table grants are not least-privilege';
    END IF;
    IF has_table_privilege('storage_cleanup_worker','storage.buckets','SELECT')
       OR has_table_privilege('storage_cleanup_worker','storage.buckets','INSERT')
       OR has_table_privilege('storage_cleanup_worker','storage.buckets','UPDATE')
       OR has_table_privilege('storage_cleanup_worker','storage.buckets','DELETE') THEN
        RAISE EXCEPTION 'Cleanup worker must not have bucket table access';
    END IF;

    SELECT count(*) INTO policy_count
    FROM pg_catalog.pg_policies
    WHERE schemaname='storage' AND tablename='objects'
      AND (
        (policyname='storage_cleanup_worker_select_managed'
         AND cmd='SELECT'
         AND roles::text[] @> ARRAY['storage_cleanup_worker']::text[]
         AND qual ILIKE '%cleanup_object_delete_allowed%'
         AND qual ILIKE '%allow_any_operation%'
         AND qual ILIKE '%delete_many%'
         AND qual ILIKE '%get_authenticated_info%')
        OR
        (policyname='storage_cleanup_worker_delete_managed'
         AND cmd='DELETE'
         AND roles::text[] @> ARRAY['storage_cleanup_worker']::text[]
         AND qual ILIKE '%cleanup_object_delete_allowed%'
         AND qual ILIKE '%allow_only_operation%'
         AND qual ILIKE '%delete_many%')
      );
    IF policy_count <> 2 THEN
        RAISE EXCEPTION 'Scoped cleanup SELECT/DELETE policies failed verification';
    END IF;
    IF (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton) IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Vervfy Storage cleanup gate must remain closed';
    END IF;
    IF to_regclass('vervfy_b2.account_deletion_gate') IS NOT NULL
       AND (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton) IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'B2 account deletion gate must remain closed';
    END IF;
END
$verify$;
