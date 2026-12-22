"""Expose a tenant-scoped, read-only held-artwork check."""

from alembic import op

revision = "0043_read_track_artwork_holds"
down_revision = "0042_b2_transfer_budgets"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
SIGNATURE = "vervfy_b2.has_held_track_artwork(text)"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("GRANT CREATE ON SCHEMA vervfy_b2 TO " + OWNER)
    # Keep the lifecycle owner column-scoped; linked_at and table-wide DML
    # remain private while the held-artwork API reads only these identities.
    op.execute(
        "GRANT SELECT(owner,track_id,object_id) ON "
        "vervfy_b2.artwork_objects TO "
        + OWNER
    )
    op.execute("SET LOCAL ROLE " + OWNER)
    op.execute("""CREATE FUNCTION vervfy_b2.has_held_track_artwork(p_track text)
        RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF p_track IS NULL OR pg_catalog.length(p_track) NOT BETWEEN 1 AND 64
               OR NOT EXISTS(SELECT 1 FROM public.tracks
                             WHERE user_id=actor AND id=p_track) THEN
                RAISE EXCEPTION 'Track unavailable' USING ERRCODE='42501';
            END IF;
            RETURN EXISTS(
                SELECT 1
                FROM vervfy_b2.artwork_objects a
                JOIN vervfy_b2.objects o
                  ON o.id=a.object_id AND o.owner=a.owner
                WHERE a.owner=actor AND a.track_id=p_track AND o.state='held'
            );
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION " + SIGNATURE + " FROM PUBLIC,app_runtime")
    op.execute("GRANT EXECUTE ON FUNCTION " + SIGNATURE + " TO app_runtime")
    op.execute("RESET ROLE")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_b2 FROM " + OWNER)


def downgrade():
    raise RuntimeError(
        "0043 is forward-only: keep the scoped held-artwork check available"
    )
