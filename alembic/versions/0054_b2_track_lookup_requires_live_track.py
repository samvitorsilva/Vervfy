"""Prevent stale B2 track mappings from resolving after track deletion."""

from alembic import op

revision = "0054_b2_track_lookup_requires_live_track"
down_revision = "0053_upload_job_worker"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0054 requires PostgreSQL")

    # Alembic creates this column as varchar(32), which cannot store this
    # descriptive revision identifier. Widen it transactionally before
    # Alembic records the successful upgrade at the end of this transaction.
    op.execute(
        "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE varchar(64)"
    )

    # CREATE OR REPLACE must run as the existing function owner. The grant is
    # transaction-scoped and removed before the migration commits, matching
    # the B2 runtime API installation in 0037.
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")

    op.execute("""
        CREATE OR REPLACE FUNCTION vervfy_b2.get_track_object(p_track text)
        RETURNS TABLE(
            id uuid,
            owner text,
            size bigint,
            digest text,
            state text,
            version text,
            content_type text
        )
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp
        AS $$
        DECLARE actor text;
        BEGIN
            actor := vervfy_b2.require_enabled_actor();

            RETURN QUERY
            SELECT o.id, o.owner, o.size, o.digest,
                   o.state, o.version, o.content_type
            FROM vervfy_b2.track_objects t
            JOIN vervfy_b2.objects o
              ON o.id = t.object_id AND o.owner = t.owner
            WHERE t.owner = actor
              AND t.track_id = p_track
              AND o.state = 'ready'
              AND EXISTS (
                  SELECT 1
                  FROM public.tracks tr
                  WHERE tr.id = p_track
                    AND tr.user_id = actor
              );
        END
        $$
    """)

    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_b2.get_track_object(text) "
        "FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.get_track_object(text) "
        "TO app_runtime"
    )

    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")


def downgrade():
    raise RuntimeError(
        "0054 is forward-only: restoring stale track lookup behavior is unsafe"
    )
