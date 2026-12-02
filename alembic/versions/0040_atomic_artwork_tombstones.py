"""Publish B2 artwork tombstones with a track-version guard."""

import sqlalchemy as sa

from alembic import op

revision = "0040_atomic_artwork_tombstones"
down_revision = "0039_b2_artwork_mappings"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return

    op.execute("""CREATE FUNCTION vervfy_b2.reset_track_artwork_if_version(
        p_track text, p_version uuid
    ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF p_track IS NULL OR length(p_track) NOT BETWEEN 1 AND 64 THEN
                RAISE EXCEPTION 'Track unavailable' USING ERRCODE='42501';
            END IF;
            PERFORM 1 FROM vervfy_b2.policy WHERE id=1 FOR UPDATE;
            UPDATE public.tracks SET has_cover=false, cover_source='unknown',
                cover_url=NULL, media_version=pg_catalog.gen_random_uuid()
              WHERE user_id=actor AND id=p_track AND media_version=p_version;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Track changed during artwork removal'
                    USING ERRCODE='40001';
            END IF;
            INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id)
              VALUES(actor,p_track,NULL);
        END $$""")

    bind = op.get_bind()
    signature = "vervfy_b2.reset_track_artwork_if_version(text,uuid)"
    grantees = bind.execute(sa.text("""
        SELECT DISTINCT CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE r.rolname END
        FROM pg_catalog.pg_proc p
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
        ) a
        LEFT JOIN pg_catalog.pg_roles r ON r.oid=a.grantee
        WHERE p.oid=pg_catalog.to_regprocedure(:signature)
          AND a.grantee<>p.proowner
    """), {"signature": signature}).scalars().all()
    for grantee in grantees:
        role = "PUBLIC" if grantee == "PUBLIC" else bind.dialect.identifier_preparer.quote(grantee)
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM {role}")
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"ALTER FUNCTION {signature} OWNER TO {OWNER}")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO app_runtime")
    op.execute("RESET ROLE")


def downgrade():
    raise RuntimeError("0040 is forward-only: retained artwork references cannot be rolled back")
