"""Install the allowlisted Auth principal and custom access-token hook."""

import sqlalchemy as sa
from alembic import op

revision = "0058_storage_cleanup_api_permissions"
down_revision = "0057_b2_account_deletion_outbox"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
OWNER = "vervfy_storage_lifecycle_owner"
SUPABASE_MIGRATION_NAME = "storage_cleanup_api_permissions"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0058 requires PostgreSQL")
    identity = bind.execute(
        sa.text("SELECT session_user,current_user")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR):
        raise RuntimeError(
            "0058 must run through the direct vervfy_prod_migrator login"
        )

    migration = bind.execute(sa.text("""
        SELECT name FROM supabase_migrations.schema_migrations
        WHERE name=:name
        ORDER BY version DESC
        LIMIT 1
    """), {"name": SUPABASE_MIGRATION_NAME}).scalar_one_or_none()
    if migration != SUPABASE_MIGRATION_NAME:
        raise RuntimeError(
            "The tracked Supabase Storage permissions migration must be applied first"
        )

    lifecycle_prerequisites = bind.execute(sa.text("""
        SELECT
          pg_catalog.has_schema_privilege(:owner,'vervfy_storage','USAGE'),
          pg_catalog.has_schema_privilege(:owner,'vervfy_storage','CREATE'),
          pg_catalog.has_schema_privilege(:owner,'public','USAGE'),
          pg_catalog.has_schema_privilege(:owner,'public','CREATE'),
          pg_catalog.pg_has_role(current_user,:owner,'SET')
    """), {"owner": OWNER}).one()
    if tuple(lifecycle_prerequisites) != (True, True, True, True, True):
        raise RuntimeError(
            "0058 requires DBA-preprovisioned lifecycle-owner USAGE/CREATE "
            "on vervfy_storage and public, plus SET ROLE membership"
        )

    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE TABLE vervfy_storage.cleanup_principals (
            user_id uuid PRIMARY KEY,
            enabled boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp()
        )
    """)
    op.execute("""
        ALTER TABLE vervfy_storage.cleanup_principals
            ENABLE ROW LEVEL SECURITY
    """)
    op.execute("""
        ALTER TABLE vervfy_storage.cleanup_principals
            FORCE ROW LEVEL SECURITY
    """)
    op.execute("""
        CREATE POLICY cleanup_principals_owner
        ON vervfy_storage.cleanup_principals
        TO vervfy_storage_lifecycle_owner
        USING(true) WITH CHECK(true)
    """)
    op.execute("""
        GRANT SELECT,INSERT,UPDATE,DELETE
        ON vervfy_storage.cleanup_principals
        TO vervfy_storage_lifecycle_owner
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.set_cleanup_principal(
            p_user_id uuid,p_enabled boolean
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF session_user<>'vervfy_prod_migrator'
               OR p_user_id IS NULL OR p_enabled IS NULL THEN
                RAISE EXCEPTION 'Cleanup principal changes require explicit migration authorization'
                    USING ERRCODE='42501';
            END IF;
            INSERT INTO vervfy_storage.cleanup_principals(
                user_id,enabled,updated_at
            ) VALUES (
                p_user_id,p_enabled,pg_catalog.clock_timestamp()
            )
            ON CONFLICT(user_id) DO UPDATE
            SET enabled=EXCLUDED.enabled,
                updated_at=pg_catalog.clock_timestamp();
            RETURN p_enabled;
        END
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
            vervfy_storage.set_cleanup_principal(uuid,boolean)
        FROM PUBLIC
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION
            vervfy_storage.set_cleanup_principal(uuid,boolean)
        TO vervfy_prod_migrator
    """)
    op.execute("RESET ROLE")

    # The DBA preflight grants temporary CREATE on public to the lifecycle
    # owner. Create the Auth hook under that owner directly; the migration
    # login never needs to own the function or hold broad public-schema DDL.
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE FUNCTION public.vervfy_storage_cleanup_access_token_hook(event jsonb)
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp
        AS $hook$
        DECLARE
            claims jsonb;
            principal_enabled boolean;
            principal_id uuid;
            auth_method text;
        BEGIN
            claims := event->'claims';
            IF claims IS NULL OR jsonb_typeof(claims)<>'object' THEN
                RAISE EXCEPTION 'Invalid Auth access-token event';
            END IF;
            principal_id := NULLIF(event->>'user_id','')::uuid;
            auth_method := event->>'authentication_method';
            SELECT enabled INTO principal_enabled
            FROM vervfy_storage.cleanup_principals
            WHERE user_id=principal_id;
            IF FOUND THEN
                IF principal_enabled IS TRUE
                   AND auth_method IN ('password','token_refresh')
                   AND claims->>'is_anonymous'='false' THEN
                    claims := pg_catalog.jsonb_set(
                        claims,'{user_role}',
                        pg_catalog.to_jsonb('storage_cleanup_worker'::text),true
                    );
                ELSE
                    claims := claims - 'user_role';
                END IF;
            END IF;
            RETURN pg_catalog.jsonb_build_object('claims',claims);
        END
        $hook$
    """)
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        REVOKE ALL ON FUNCTION
            public.vervfy_storage_cleanup_access_token_hook(jsonb)
        FROM PUBLIC,anon,authenticated,service_role
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION
            public.vervfy_storage_cleanup_access_token_hook(jsonb)
        TO supabase_auth_admin
    """)
    op.execute("RESET ROLE")


    op.execute(f"SET LOCAL ROLE {OWNER}")
    principal_table = bind.execute(sa.text("""
        SELECT c.relrowsecurity,c.relforcerowsecurity,
               pg_catalog.pg_get_userbyid(c.relowner) AS owner,
               (SELECT count(*) FROM vervfy_storage.cleanup_principals) AS principal_count
        FROM pg_catalog.pg_class c
        WHERE c.oid='vervfy_storage.cleanup_principals'::regclass
    """)).mappings().one()
    op.execute("RESET ROLE")
    if (
        not principal_table.relrowsecurity
        or not principal_table.relforcerowsecurity
        or principal_table.owner != OWNER
        or principal_table.principal_count != 0
    ):
        raise RuntimeError(
            "Cleanup principal table must be owner-only, RLS-protected, and initially empty"
        )

    hook = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner) AS owner,
               p.prosecdef
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'public.vervfy_storage_cleanup_access_token_hook(jsonb)'
        )
    """)).mappings().one_or_none()
    if (
        hook is None
        or hook.owner != OWNER
        or not hook.prosecdef
        or not bind.execute(sa.text("""
            SELECT
                pg_catalog.has_function_privilege(
                    'supabase_auth_admin',
                    'public.vervfy_storage_cleanup_access_token_hook(jsonb)',
                    'EXECUTE'
                )
                AND pg_catalog.has_schema_privilege(
                    'supabase_auth_admin','public','USAGE'
                )
        """)).scalar_one()
    ):
        raise RuntimeError("Supabase Auth cleanup-token hook is not least-privilege")

    helper = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner) AS owner,
               p.prosecdef,
               pg_catalog.pg_get_functiondef(p.oid) AS definition
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'public.vervfy_storage_cleanup_object_delete_allowed(text,text)'
        )
    """)).mappings().one_or_none()
    if (
        helper is None
        or helper.owner != OWNER
        or not helper.prosecdef
        or "user_role" not in helper.definition
        or "cleanup_principals" not in helper.definition
        or "claim_token" not in helper.definition
        or "lease_until" not in helper.definition
        or "supabase_storage_admin" not in helper.definition
        or "authenticator" in helper.definition
    ):
        raise RuntimeError("Storage RLS helper is not bound to the allowlisted cleanup principal")

    policies = bind.execute(sa.text("""
        SELECT policyname,cmd,permissive,roles::text[] AS roles,qual,with_check
        FROM pg_catalog.pg_policies
        WHERE schemaname='storage' AND tablename='objects'
          AND policyname IN (
            'storage_cleanup_worker_select_managed',
            'storage_cleanup_worker_delete_managed',
            'storage_cleanup_identity_restrict_all'
          )
    """)).mappings().all()
    by_name = {row.policyname: row for row in policies}
    select_policy = by_name.get("storage_cleanup_worker_select_managed")
    delete_policy = by_name.get("storage_cleanup_worker_delete_managed")
    restrictive_policy = by_name.get("storage_cleanup_identity_restrict_all")
    if (
        len(policies) != 3
        or select_policy is None
        or select_policy.cmd != "SELECT"
        or "authenticated" not in select_policy.roles
        or "vervfy_storage_cleanup_object_delete_allowed" not in select_policy.qual
        or "allow_any_operation" not in select_policy.qual
        or "delete_many" not in select_policy.qual
        or "get_authenticated_info" not in select_policy.qual
        or delete_policy is None
        or delete_policy.cmd != "DELETE"
        or "authenticated" not in delete_policy.roles
        or "vervfy_storage_cleanup_object_delete_allowed" not in delete_policy.qual
        or "allow_only_operation" not in delete_policy.qual
        or "delete_many" not in delete_policy.qual
        or restrictive_policy is None
        or restrictive_policy.cmd != "ALL"
        or restrictive_policy.permissive != "RESTRICTIVE"
        or "authenticated" not in restrictive_policy.roles
        or "vervfy_storage_cleanup_object_delete_allowed" not in restrictive_policy.qual
        or "user_role" not in restrictive_policy.qual
        or "user_role" not in restrictive_policy.with_check
    ):
        raise RuntimeError("Storage cleanup RLS policies are not operation-scoped")

    if not bind.execute(sa.text("""
        SELECT pg_catalog.has_function_privilege(
            'vervfy_prod_migrator',
            'vervfy_storage.set_cleanup_principal(uuid,boolean)',
            'EXECUTE'
        )
    """)).scalar_one():
        raise RuntimeError("Migration login cannot manage the cleanup principal allowlist")

    # Each gate is readable only by its dedicated owner. Verify them under
    # their respective least-privilege roles rather than widening either ACL.
    op.execute("SET LOCAL ROLE vervfy_b2_deletion_owner")
    b2_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one()
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {OWNER}")
    storage_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one()
    op.execute("RESET ROLE")
    if (storage_gate, b2_gate) != (False, False):
        raise RuntimeError("0058 must leave both physical deletion gates closed")


def downgrade():
    raise RuntimeError(
        "0058 is forward-only: revoke the Auth hook and cleanup principal manually"
    )
