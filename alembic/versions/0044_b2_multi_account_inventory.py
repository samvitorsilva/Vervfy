"""Validate shared B2 inventory without crossing object-access boundaries."""

from alembic import op

revision = "0044_b2_multi_account_inventory"
down_revision = "0043_read_track_artwork_holds"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
SIGNATURE = "vervfy_b2.inventory_matches(uuid[],bigint[],text[])"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("GRANT CREATE ON SCHEMA vervfy_b2 TO " + OWNER)
    op.execute("SET LOCAL ROLE " + OWNER)
    op.execute("""CREATE FUNCTION vervfy_b2.inventory_matches(
        p_ids uuid[],p_sizes bigint[],p_versions text[]
    ) RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            PERFORM vervfy_b2.require_enabled_actor();
            IF p_ids IS NULL OR p_sizes IS NULL OR p_versions IS NULL
               OR cardinality(p_ids)<>cardinality(p_sizes)
               OR cardinality(p_ids)<>cardinality(p_versions)
               OR cardinality(p_ids)>1000
               OR coalesce(array_ndims(p_ids),1)<>1
               OR coalesce(array_ndims(p_sizes),1)<>1
               OR coalesce(array_ndims(p_versions),1)<>1 THEN
                RETURN false;
            END IF;
            IF EXISTS (
                SELECT 1
                FROM unnest(p_ids,p_sizes,p_versions) AS item(object_id,object_size,object_version)
                WHERE object_id IS NULL OR object_size IS NULL OR object_size<=0
                   OR object_version IS NULL
                   OR length(object_version) NOT BETWEEN 1 AND 1024
                   OR object_version='null'
            ) OR cardinality(p_ids)<>(
                SELECT count(DISTINCT object_id) FROM unnest(p_ids) AS item(object_id)
            ) THEN
                RETURN false;
            END IF;
            RETURN NOT EXISTS (
                SELECT 1
                FROM unnest(p_ids,p_sizes,p_versions) AS item(object_id,object_size,object_version)
                WHERE NOT EXISTS (
                    SELECT 1 FROM vervfy_b2.objects AS object
                    WHERE object.id=item.object_id
                      AND object.size=item.object_size
                      AND (object.version IS NULL OR object.version=item.object_version)
                )
            );
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION " + SIGNATURE + " FROM PUBLIC,app_runtime")
    op.execute("GRANT EXECUTE ON FUNCTION " + SIGNATURE + " TO app_runtime")
    op.execute("RESET ROLE")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_b2 FROM " + OWNER)


def downgrade():
    raise RuntimeError(
        "0044 is forward-only: shared inventory validation must remain available"
    )
