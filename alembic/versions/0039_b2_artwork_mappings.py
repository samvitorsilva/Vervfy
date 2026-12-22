"""Add tenant-owned B2 artwork mappings and image object types."""

import sqlalchemy as sa

from alembic import op

revision = "0039_b2_artwork_mappings"
down_revision = "0038_b2_direct_upload"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/avif")


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return

    # Content types are part of the immutable retained object identity. Images
    # use the same object ledger and shared tenant/global quota as audio.
    op.execute("ALTER TABLE vervfy_b2.objects DROP CONSTRAINT objects_content_type_check")
    values = ",".join("'" + value + "'" for value in (
        "audio/mpeg", "audio/mp4", "audio/flac", "audio/ogg", "audio/wav",
        "audio/x-wav", "audio/aac", *IMAGE_TYPES,
    ))
    op.execute(
        "ALTER TABLE vervfy_b2.objects ADD CONSTRAINT b2_object_content_type "
        f"CHECK(content_type IN ({values}))"
    )

    op.execute("""CREATE TABLE vervfy_b2.artwork_objects (
        revision bigint GENERATED ALWAYS AS IDENTITY,
        owner text NOT NULL CHECK(owner ~ '^[A-Za-z0-9_-]{1,32}$'),
        track_id varchar(64) NOT NULL CHECK(length(track_id)>0),
        object_id uuid UNIQUE,
        linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(owner,track_id,revision),
        FOREIGN KEY(owner,object_id) REFERENCES vervfy_b2.objects(owner,id)
    )""")
    op.execute("REVOKE ALL ON vervfy_b2.artwork_objects FROM PUBLIC")
    for role in op.get_bind().execute(sa.text("""
        SELECT DISTINCT r.rolname
        FROM pg_catalog.pg_class c
        CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
        JOIN pg_catalog.pg_roles r ON r.oid=a.grantee
        WHERE c.oid='vervfy_b2.artwork_objects'::regclass
          AND a.grantee<>c.relowner
    """)).scalars().all():
        quoted = op.get_bind().dialect.identifier_preparer.quote(role)
        op.execute(f"REVOKE ALL ON vervfy_b2.artwork_objects FROM {quoted}")
    for column, grantee in op.get_bind().execute(sa.text("""
        SELECT DISTINCT a.attname,
               CASE WHEN acl.grantee=0 THEN 'PUBLIC' ELSE r.rolname END
        FROM pg_catalog.pg_attribute a
        CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) acl
        LEFT JOIN pg_catalog.pg_roles r ON r.oid=acl.grantee
        WHERE a.attrelid='vervfy_b2.artwork_objects'::regclass
          AND a.attnum>0 AND NOT a.attisdropped
          AND acl.grantee<>(SELECT relowner FROM pg_catalog.pg_class
                            WHERE oid='vervfy_b2.artwork_objects'::regclass)
    """)).all():
        quoted_column = op.get_bind().dialect.identifier_preparer.quote(column)
        role = (
            "PUBLIC"
            if grantee == "PUBLIC"
            else op.get_bind().dialect.identifier_preparer.quote(grantee)
        )
        op.execute(
            f"REVOKE ALL ({quoted_column}) ON TABLE vervfy_b2.artwork_objects FROM {role}"
        )
    op.execute("ALTER TABLE vervfy_b2.artwork_objects ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vervfy_b2.artwork_objects FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY b2_artwork_owner ON vervfy_b2.artwork_objects "
        f"TO {OWNER} USING(true) WITH CHECK(true)"
    )

    op.execute(f"GRANT USAGE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(
        f"GRANT SELECT(owner,track_id,object_id,revision) ON vervfy_b2.artwork_objects TO {OWNER}"
    )
    op.execute(
        f"GRANT INSERT(owner,track_id,object_id) ON vervfy_b2.artwork_objects TO {OWNER}"
    )
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""CREATE FUNCTION vervfy_b2.reserve_track_artwork(
        p_id uuid,p_track text,p_size bigint,p_digest text,p_content_type text
    ) RETURNS uuid LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text; policy_row vervfy_b2.policy%ROWTYPE;
                total_used numeric; tenant_used numeric;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF p_track IS NULL OR length(p_track) NOT BETWEEN 1 AND 64
               OR NOT EXISTS(SELECT 1 FROM public.tracks
                             WHERE user_id=actor AND id=p_track) THEN
                RAISE EXCEPTION 'Track unavailable' USING ERRCODE='42501';
            END IF;
            IF p_size IS NULL OR p_size NOT BETWEEN 1 AND 67108864
               OR p_digest IS NULL OR p_digest !~ '^[a-f0-9]{64}$'
               OR p_content_type IS NULL
               OR p_content_type NOT IN ('image/jpeg','image/png','image/webp','image/avif') THEN
                RAISE EXCEPTION 'Invalid B2 artwork reservation' USING ERRCODE='22023';
            END IF;
            IF current_setting('transaction_isolation')<>'read committed' THEN
                RAISE EXCEPTION 'B2 quota requires READ COMMITTED' USING ERRCODE='55000';
            END IF;
            -- Lock in the same order as audio reservation; the insert's existing
            -- quota trigger enforces B2, combined provider and tenant ceilings.
            SELECT * INTO STRICT policy_row FROM vervfy_b2.policy WHERE id=1 FOR UPDATE;
            IF (policy_row.bucket,policy_row.region,policy_row.endpoint)<>
               ('vervfy-aiudio','us-east-005','https://s3.us-east-005.backblazeb2.com') THEN
                RAISE EXCEPTION 'B2 destination mismatch' USING ERRCODE='55000';
            END IF;
            SELECT coalesce(sum(size),0),coalesce(sum(size) FILTER(WHERE owner=actor),0)
              INTO total_used,tenant_used FROM vervfy_b2.objects;
            IF total_used+p_size>least(policy_row.storage_limit,9000000000)
               OR tenant_used+p_size>policy_row.tenant_limit THEN
                RAISE EXCEPTION 'B2 retained storage ceiling reached' USING ERRCODE='54000';
            END IF;
            INSERT INTO vervfy_b2.objects(id,owner,size,digest,state,version,content_type)
              VALUES(p_id,actor,p_size,p_digest,'held',NULL,p_content_type);
            INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id)
              VALUES(actor,p_track,p_id);
            RETURN p_id;
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.get_track_artwork(p_track text)
        RETURNS TABLE(id uuid,owner text,size bigint,digest text,state text,version text,content_type text)
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text; reset_revision bigint;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            SELECT coalesce(max(a.revision),0) INTO reset_revision
              FROM vervfy_b2.artwork_objects a
              WHERE a.owner=actor AND a.track_id=p_track AND a.object_id IS NULL;
            RETURN QUERY SELECT o.id,o.owner,o.size,o.digest,o.state,o.version,o.content_type
              FROM vervfy_b2.artwork_objects a
              JOIN vervfy_b2.objects o ON o.id=a.object_id AND o.owner=a.owner
              WHERE a.owner=actor AND a.track_id=p_track AND a.revision>reset_revision
                AND o.state='ready'
                AND EXISTS(SELECT 1 FROM public.tracks t
                           WHERE t.user_id=actor AND t.id=p_track)
              ORDER BY a.revision DESC LIMIT 1;
            RETURN;
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.reset_track_artwork(p_track text)
        RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF p_track IS NULL OR length(p_track) NOT BETWEEN 1 AND 64
               OR NOT EXISTS(SELECT 1 FROM public.tracks
                             WHERE user_id=actor AND id=p_track) THEN
                RAISE EXCEPTION 'Track unavailable' USING ERRCODE='42501';
            END IF;
            PERFORM 1 FROM vervfy_b2.policy WHERE id=1 FOR UPDATE;
            INSERT INTO vervfy_b2.artwork_objects(owner,track_id,object_id)
              VALUES(actor,p_track,NULL);
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.guard_artwork_link() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            RAISE EXCEPTION 'B2 artwork references are retained and immutable'
                USING ERRCODE='55000';
        END $$""")
    signatures = (
        "reserve_track_artwork(uuid,text,bigint,text,text)",
        "get_track_artwork(text)",
        "reset_track_artwork(text)",
        "guard_artwork_link()",
    )
    bind = op.get_bind()
    for signature in signatures:
        qualified = "vervfy_b2." + signature
        grantees = bind.execute(
            sa.text("""
                SELECT DISTINCT CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE r.rolname END
                FROM pg_catalog.pg_proc p
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
                ) a
                LEFT JOIN pg_catalog.pg_roles r ON r.oid=a.grantee
                WHERE p.oid=pg_catalog.to_regprocedure(:signature)
                  AND a.grantee<>p.proowner
            """),
            {"signature": qualified},
        ).scalars().all()
        for grantee in grantees:
            role = (
                "PUBLIC"
                if grantee == "PUBLIC"
                else bind.dialect.identifier_preparer.quote(grantee)
            )
            op.execute(f"REVOKE ALL ON FUNCTION {qualified} FROM {role}")
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.reserve_track_artwork(uuid,text,bigint,text,text) TO app_runtime"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.get_track_artwork(text) TO app_runtime"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.reset_track_artwork(text) TO app_runtime"
    )
    migration_role = bind.dialect.identifier_preparer.quote(
        bind.execute(sa.text("SELECT session_user")).scalar_one()
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.guard_artwork_link() TO "
        + migration_role
    )
    op.execute("RESET ROLE")
    op.execute("""CREATE TRIGGER b2_artwork_link_immutable
        BEFORE UPDATE OR DELETE ON vervfy_b2.artwork_objects FOR EACH ROW
        EXECUTE FUNCTION vervfy_b2.guard_artwork_link()""")
    op.execute("""CREATE TRIGGER b2_artwork_link_no_truncate
        BEFORE TRUNCATE ON vervfy_b2.artwork_objects FOR EACH STATEMENT
        EXECUTE FUNCTION vervfy_b2.guard_artwork_link()""")
    # PostgreSQL checks EXECUTE when CREATE TRIGGER runs. Keep this grant
    # migration-local and remove it before commit; trigger execution does not
    # require the table owner to retain function privileges.
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION vervfy_b2.guard_artwork_link() FROM "
        + migration_role
    )
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")


def downgrade():
    raise RuntimeError("0039 is forward-only: retained artwork references cannot be rolled back")
