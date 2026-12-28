-- Scoped Supabase Storage permissions for the managed cleanup worker.
-- Apply only after Alembic 0057_b2_account_deletion_outbox is installed.
-- This migration grants no bucket-wide read/write access and never edits storage.objects rows.

DO $preflight$
BEGIN
    IF current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Storage cleanup permissions must run as the project postgres role';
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
        RAISE EXCEPTION 'Postgres cannot assume the lifecycle owner role';
    END IF;
    IF NOT pg_catalog.has_schema_privilege(
        'authenticated','storage','USAGE'
    ) OR NOT pg_catalog.has_function_privilege(
        'authenticated','storage.allow_any_operation(text[])','EXECUTE'
    ) OR NOT pg_catalog.has_function_privilege(
        'authenticated','storage.allow_only_operation(text)','EXECUTE'
    ) THEN
        RAISE EXCEPTION 'Authenticated Storage role cannot evaluate operation-scoped policies';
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
            'storage_cleanup_worker_delete_managed',
            'storage_cleanup_identity_restrict_all'
          )
    ) THEN
        RAISE EXCEPTION 'Cleanup Storage policy names already exist; inspect before migration';
    END IF;
    IF to_regprocedure('public.vervfy_storage_cleanup_object_delete_allowed(text,text)') IS NOT NULL THEN
        RAISE EXCEPTION 'Cleanup Storage authorization helper already exists; inspect before migration';
    END IF;
END
$preflight$;

-- Auth does not have public-schema USAGE by default; it must resolve the
-- configured Postgres custom access-token hook in this schema.
GRANT USAGE ON SCHEMA public TO supabase_auth_admin;
-- The lifecycle owner needs only public-schema DDL for its scoped helper.
-- It does not need access to the Storage schema or Storage helper functions.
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
    -- Supabase Storage connects as supabase_storage_admin, then applies
    -- the JWT role for each request. PostgREST's authenticator role is not
    -- the Storage connection identity.
    IF session_user <> 'supabase_storage_admin' THEN
        RETURN false;
    END IF;

    claims := NULLIF(current_setting('request.jwt.claims', true), '')::jsonb;
    IF claims IS NULL
       OR claims->>'role' IS DISTINCT FROM 'authenticated'
       OR claims->>'user_role' IS DISTINCT FROM 'storage_cleanup_worker'
       OR COALESCE((claims->>'exp')::bigint, 0)
            <= EXTRACT(EPOCH FROM statement_timestamp())::bigint THEN
        RETURN false;
    END IF;

    -- Operation names are enforced by the Storage RLS policies, where the
    -- authenticated Storage request role can call Storage's own helper.
    IF p_bucket_id IS DISTINCT FROM 'songs' OR p_name IS NULL
       OR claims->>'sub' IS NULL THEN
        RETURN false;
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM vervfy_storage.cleanup_principals AS principal
        CROSS JOIN vervfy_storage.objects AS o
        JOIN vervfy_storage.cleanup_jobs AS j
          ON j.object_id=o.id
        JOIN vervfy_storage.namespaces AS n
          ON n.id=o.namespace_id
        WHERE principal.user_id::text=claims->>'sub'
          AND principal.enabled IS TRUE
          AND o.namespace_id=1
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
    TO authenticated;

RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM vervfy_storage_lifecycle_owner;

-- The cleanup identity uses a normal Auth JWT with a server-issued custom
-- user_role claim. It receives no custom Postgres role membership or extra
-- table grants. Supabase's policy_grants extension permits the project
-- postgres role to create policies on storage.objects without changing the
-- managed table owner or assuming supabase_storage_admin.

CREATE POLICY storage_cleanup_worker_select_managed
ON storage.objects
FOR SELECT
TO authenticated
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
TO authenticated
USING (
    bucket_id='songs'
    AND storage.allow_only_operation('object.delete_many')
    AND public.vervfy_storage_cleanup_object_delete_allowed(bucket_id,name)
);

CREATE POLICY storage_cleanup_identity_restrict_all
ON storage.objects
AS RESTRICTIVE
FOR ALL
TO authenticated
USING (
    (NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'user_role')
        IS DISTINCT FROM 'storage_cleanup_worker'
    OR (
        storage.allow_any_operation(ARRAY[
            'object.delete_many',
            'object.get_authenticated_info'
        ]::text[])
        AND public.vervfy_storage_cleanup_object_delete_allowed(bucket_id,name)
    )
)
WITH CHECK (
    (NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'user_role')
        IS DISTINCT FROM 'storage_cleanup_worker'
);

DO $verify$
DECLARE
    policy_count integer;
BEGIN
    IF NOT pg_catalog.has_schema_privilege(
        'supabase_auth_admin','public','USAGE'
    ) THEN
        RAISE EXCEPTION 'Supabase Auth cannot resolve its public custom access-token hook';
    END IF;
    IF NOT has_table_privilege('authenticated','storage.objects','SELECT')
       OR NOT has_table_privilege('authenticated','storage.objects','DELETE')
       OR NOT pg_catalog.has_schema_privilege(
           'authenticated','storage','USAGE'
       )
       OR NOT pg_catalog.has_function_privilege(
           'authenticated','storage.allow_any_operation(text[])','EXECUTE'
       )
       OR NOT pg_catalog.has_function_privilege(
           'authenticated','storage.allow_only_operation(text)','EXECUTE'
       ) THEN
        RAISE EXCEPTION 'Authenticated Storage API role lacks required object or helper permissions';
    END IF;

    SELECT count(*) INTO policy_count
    FROM pg_catalog.pg_policies
    WHERE schemaname='storage' AND tablename='objects'
      AND (
        (policyname='storage_cleanup_worker_select_managed'
         AND cmd='SELECT'
         AND roles::text[] @> ARRAY['authenticated']::text[]
         AND qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
         AND qual ILIKE '%allow_any_operation%'
         AND qual ILIKE '%delete_many%'
         AND qual ILIKE '%get_authenticated_info%')
        OR
        (policyname='storage_cleanup_worker_delete_managed'
         AND cmd='DELETE'
         AND roles::text[] @> ARRAY['authenticated']::text[]
         AND qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
         AND qual ILIKE '%allow_only_operation%'
         AND qual ILIKE '%delete_many%')
        OR
        (policyname='storage_cleanup_identity_restrict_all'
         AND cmd='ALL'
         AND permissive='RESTRICTIVE'
         AND roles::text[] @> ARRAY['authenticated']::text[]
         AND qual ILIKE '%vervfy_storage_cleanup_object_delete_allowed%'
         AND qual ILIKE '%user_role%'
         AND with_check ILIKE '%user_role%')
      );
    IF policy_count <> 3 THEN
        RAISE EXCEPTION 'Scoped cleanup SELECT/DELETE policies failed verification';
    END IF;
    IF (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton) IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Vervfy Storage cleanup gate must remain closed';
    END IF;
    IF (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton) IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'B2 account deletion gate must remain closed';
    END IF;
END
$verify$;
