"""Atomically publish an owned, verified B2 object with its library row."""
from alembic import op

revision = "0038_b2_direct_upload"
down_revision = "0037_b2_track_runtime_api"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    owner = "vervfy_storage_lifecycle_owner"
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {owner}")
    op.execute(f"SET LOCAL ROLE {owner}")
    op.execute("""CREATE FUNCTION vervfy_b2.link_ready_track(track text,obj uuid)
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text := vervfy_b2.require_enabled_actor();
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM public.tracks WHERE user_id=actor AND id=track)
             OR NOT EXISTS (SELECT 1 FROM vervfy_b2.objects WHERE owner=actor AND id=obj
                            AND digest=track AND state='ready') THEN
             RAISE EXCEPTION 'Invalid track mapping' USING ERRCODE='42501';
          END IF;
          INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id) VALUES(actor,track,obj);
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION vervfy_b2.link_ready_track(text,uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION vervfy_b2.link_ready_track(text,uuid) TO app_runtime")
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {owner}")


def downgrade():
    raise RuntimeError("Forward-only storage migration")
