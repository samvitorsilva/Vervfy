"""Expose the shared TheAudioDB track-cover cache to the application runtime."""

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


def downgrade():
    raise RuntimeError(
        "0048 is forward-only; remove cache access only through a reviewed security migration"
    )
