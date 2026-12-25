"""Expose the shared TheAudioDB track-cover cache to the application runtime."""

import sqlalchemy as sa

from alembic import op

revision = "0048_track_cover_cache_reader"
down_revision = "0047_recording_claim_guards"
branch_labels = None
depends_on = None

OWNER = "vervfy_rls_data_owner"
APP_RUNTIME = "app_runtime"
EXPOSED_ROLES = ("anon", "authenticated", "service_role")
SCHEMA = "vervfy_cover_cache"
SIGNATURE = f"{SCHEMA}.track_covers_for_keys(text[])"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(f"CREATE SCHEMA {SCHEMA} AUTHORIZATION current_user")
    op.execute(f"REVOKE ALL ON SCHEMA {SCHEMA} FROM PUBLIC")
    op.execute(f"GRANT USAGE,CREATE ON SCHEMA {SCHEMA} TO {OWNER}")
    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {APP_RUNTIME}")
    # The SECURITY DEFINER owner reads the shared cache; keep direct cache
    # access unavailable to app_runtime and all exposed client roles.
    op.execute(f"GRANT SELECT ON TABLE public.track_cover_cache TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.track_covers_for_keys(p_keys text[])
        RETURNS TABLE(
            cache_key text,normalized_artist text,normalized_title text,
            audiodb_album_id text,cover_url text,status text,fetched_at timestamptz
        )
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF p_keys IS NULL THEN
                RAISE EXCEPTION 'track-cover cache keys are required'
                    USING ERRCODE='22004';
            END IF;
            IF cardinality(p_keys)>500 THEN
                RAISE EXCEPTION 'track-cover cache batch exceeds 500 entries'
                    USING ERRCODE='22023';
            END IF;
            RETURN QUERY
                SELECT c.cache_key::text,c.normalized_artist::text,
                       c.normalized_title::text,c.audiodb_album_id::text,
                       c.cover_url,c.status::text,c.fetched_at
                FROM public.track_cover_cache AS c
                WHERE c.cache_key=ANY(p_keys);
        END
        $$;
    """)
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER}")
    exposed = ", ".join(EXPOSED_ROLES)
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC,{exposed}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {APP_RUNTIME}")

    verification = bind.execute(sa.text("""
        SELECT
            schema_owner.rolname AS schema_owner,
            function_owner.rolname AS function_owner,
            function.prosecdef AS function_security_definer,
            function.provolatile = 's' AS function_stable,
            pg_catalog.has_schema_privilege(
                'vervfy_rls_data_owner', 'vervfy_cover_cache', 'CREATE'
            ) AS owner_schema_create,
            pg_catalog.has_schema_privilege('app_runtime', 'vervfy_cover_cache', 'USAGE')
                AS runtime_schema_usage,
            pg_catalog.has_function_privilege(
                'app_runtime',
                'vervfy_cover_cache.track_covers_for_keys(text[])',
                'EXECUTE'
            ) AS runtime_function_execute,
            pg_catalog.has_table_privilege(
                'vervfy_rls_data_owner', 'public.track_cover_cache', 'SELECT'
            ) AS owner_cache_select,
            pg_catalog.has_schema_privilege('anon', 'vervfy_cover_cache', 'USAGE')
                AS anon_schema_usage,
            pg_catalog.has_schema_privilege('authenticated', 'vervfy_cover_cache', 'USAGE')
                AS authenticated_schema_usage,
            pg_catalog.has_schema_privilege('service_role', 'vervfy_cover_cache', 'USAGE')
                AS service_schema_usage,
            pg_catalog.has_function_privilege(
                'anon', 'vervfy_cover_cache.track_covers_for_keys(text[])', 'EXECUTE'
            ) AS anon_function_execute,
            pg_catalog.has_function_privilege(
                'authenticated', 'vervfy_cover_cache.track_covers_for_keys(text[])', 'EXECUTE'
            ) AS authenticated_function_execute,
            pg_catalog.has_function_privilege(
                'service_role', 'vervfy_cover_cache.track_covers_for_keys(text[])', 'EXECUTE'
            ) AS service_function_execute
        FROM pg_catalog.pg_namespace AS namespace
        JOIN pg_catalog.pg_roles AS schema_owner
          ON schema_owner.oid = namespace.nspowner
        JOIN pg_catalog.pg_proc AS function
          ON function.pronamespace = namespace.oid
         AND function.proname = 'track_covers_for_keys'
         AND function.pronargs = 1
         AND function.proargtypes[0] = 'text[]'::pg_catalog.regtype
        JOIN pg_catalog.pg_roles AS function_owner
          ON function_owner.oid = function.proowner
        WHERE namespace.nspname = 'vervfy_cover_cache'
    """)).one()
    if (
        verification.schema_owner != bind.exec_driver_sql("SELECT current_user").scalar_one()
        or verification.function_owner != OWNER
        or not verification.function_security_definer
        or not verification.function_stable
        or verification.owner_schema_create
        or not verification.runtime_schema_usage
        or not verification.runtime_function_execute
        or not verification.owner_cache_select
        or any((
            verification.anon_schema_usage,
            verification.authenticated_schema_usage,
            verification.service_schema_usage,
            verification.anon_function_execute,
            verification.authenticated_function_execute,
            verification.service_function_execute,
        ))
    ):
        raise RuntimeError("0048 track-cover cache reader privileges failed verification")


def downgrade():
    raise RuntimeError(
        "0048 is forward-only; remove cache access only through a reviewed security migration"
    )
