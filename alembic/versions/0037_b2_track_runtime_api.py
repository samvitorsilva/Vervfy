"""Add dormant track/object mapping and scoped B2 runtime procedures."""

from alembic import op

revision = "0037_b2_track_runtime_api"
down_revision = "0036_b2_disabled"
branch_labels = None
depends_on = None
OWNER = "vervfy_storage_lifecycle_owner"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute(
        "ALTER TABLE vervfy_b2.policy ADD COLUMN enabled boolean NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE vervfy_b2.objects ADD CONSTRAINT b2_owner_object_unique UNIQUE(owner,id)"
    )
    op.execute("""CREATE TABLE vervfy_b2.track_objects (
        owner text NOT NULL CHECK(owner ~ '^[A-Za-z0-9_-]{1,32}$'),
        track_id varchar(64) NOT NULL CHECK(length(track_id)>0),
        object_id uuid NOT NULL UNIQUE,
        linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(owner,track_id),
        FOREIGN KEY(owner,object_id) REFERENCES vervfy_b2.objects(owner,id)
    )""")
    op.execute("REVOKE ALL ON vervfy_b2.track_objects FROM PUBLIC")
    op.execute("ALTER TABLE vervfy_b2.track_objects ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vervfy_b2.track_objects FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY b2_track_owner ON vervfy_b2.track_objects TO {OWNER} USING(true) WITH CHECK(true)"
    )

    op.execute(f"GRANT USAGE ON SCHEMA vervfy_b2 TO {OWNER}, app_runtime")
    # Functions must be owned by the narrowly privileged lifecycle role, but it
    # only needs schema CREATE during this transactional migration.
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute("GRANT SELECT,UPDATE ON vervfy_b2.policy TO " + OWNER)
    op.execute("GRANT SELECT,INSERT,UPDATE ON vervfy_b2.objects TO " + OWNER)
    op.execute("GRANT SELECT,INSERT ON vervfy_b2.egress TO " + OWNER)
    op.execute("GRANT SELECT,INSERT ON vervfy_b2.track_objects TO " + OWNER)
    op.execute("GRANT SELECT(id) ON public.users TO " + OWNER)
    op.execute("GRANT SELECT(user_id,id) ON public.tracks TO " + OWNER)
    op.execute(
        f"CREATE POLICY b2_runtime_policy ON vervfy_b2.policy TO {OWNER} USING(true) WITH CHECK(true)"
    )
    op.execute(
        f"CREATE POLICY b2_runtime_insert ON vervfy_b2.objects FOR INSERT TO {OWNER} WITH CHECK(true)"
    )
    op.execute(
        f"CREATE POLICY b2_runtime_update ON vervfy_b2.objects FOR UPDATE TO {OWNER} USING(true) WITH CHECK(true)"
    )
    op.execute(
        f"CREATE POLICY b2_runtime_egress_read ON vervfy_b2.egress FOR SELECT TO {OWNER} USING(true)"
    )
    op.execute(
        f"CREATE POLICY b2_runtime_egress_insert ON vervfy_b2.egress FOR INSERT TO {OWNER} WITH CHECK(true)"
    )

    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""CREATE FUNCTION vervfy_b2.require_enabled_actor() RETURNS text
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=current_setting('app.current_user_id',true);
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{1,32}$'
               OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor)
               OR NOT (SELECT enabled FROM vervfy_b2.policy WHERE id=1) THEN
                RAISE EXCEPTION 'B2 storage is disabled or account context is missing' USING ERRCODE='42501';
            END IF;
            RETURN actor;
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.reserve_object(
        p_id uuid,p_size bigint,p_digest text,p_content_type text
    ) RETURNS uuid LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text; policy_row vervfy_b2.policy%ROWTYPE;
                total_used numeric; tenant_used numeric;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF current_setting('transaction_isolation')<>'read committed' THEN
                RAISE EXCEPTION 'B2 quota requires READ COMMITTED' USING ERRCODE='55000';
            END IF;
            IF p_size IS NULL OR p_size NOT BETWEEN 1 AND 67108864
               OR p_digest !~ '^[a-f0-9]{64}$'
               OR p_content_type NOT IN ('audio/mpeg','audio/mp4','audio/flac','audio/ogg','audio/wav','audio/x-wav','audio/aac') THEN
                RAISE EXCEPTION 'Invalid B2 object reservation' USING ERRCODE='22023';
            END IF;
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
            RETURN p_id;
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.mark_object_ready(p_id uuid,p_version text) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text; changed integer;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF p_version IS NULL OR length(p_version) NOT BETWEEN 1 AND 1024 OR p_version='null' THEN
                RAISE EXCEPTION 'Invalid B2 version' USING ERRCODE='22023';
            END IF;
            UPDATE vervfy_b2.objects SET state='ready',version=p_version
              WHERE id=p_id AND owner=actor AND state='held';
            GET DIAGNOSTICS changed=ROW_COUNT;
            IF changed<>1 THEN RAISE EXCEPTION 'B2 allocation is not held' USING ERRCODE='42501'; END IF;
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.get_object(p_id uuid)
        RETURNS TABLE(id uuid,owner text,size bigint,digest text,state text,version text,content_type text)
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            RETURN QUERY SELECT o.id,o.owner,o.size,o.digest,o.state,o.version,o.content_type
              FROM vervfy_b2.objects o WHERE o.id=p_id AND o.owner=actor AND o.state='ready';
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.inventory_match(p_id uuid,p_size bigint,p_version text)
        RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            RETURN EXISTS(SELECT 1 FROM vervfy_b2.objects o
              WHERE o.id=p_id AND o.owner=actor AND o.size=p_size
                AND (o.version IS NULL OR o.version=p_version));
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.charge_egress(p_bytes bigint) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text; policy_row vervfy_b2.policy%ROWTYPE;
                daily bigint; monthly bigint; tenant_daily bigint; tenant_monthly bigint;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF current_setting('transaction_isolation')<>'read committed' OR p_bytes NOT BETWEEN 1 AND 67108864 THEN
                RAISE EXCEPTION 'Invalid B2 bandwidth reservation' USING ERRCODE='22023';
            END IF;
            SELECT * INTO STRICT policy_row FROM vervfy_b2.policy WHERE id=1 FOR UPDATE;
            WITH bounds AS (SELECT date_trunc('day',clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS day,
                date_trunc('month',clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS month)
            SELECT coalesce(sum(bytes) FILTER(WHERE charged_at>=day),0),coalesce(sum(bytes),0),
              coalesce(sum(bytes) FILTER(WHERE charged_at>=day AND owner=actor),0),coalesce(sum(bytes) FILTER(WHERE owner=actor),0)
              INTO daily,monthly,tenant_daily,tenant_monthly FROM vervfy_b2.egress CROSS JOIN bounds WHERE charged_at>=month;
            IF daily+p_bytes>policy_row.daily_limit OR monthly+p_bytes>policy_row.monthly_limit
              OR tenant_daily+p_bytes>policy_row.tenant_daily_limit OR tenant_monthly+p_bytes>policy_row.tenant_monthly_limit THEN
                RAISE EXCEPTION 'B2 bandwidth ceiling reached' USING ERRCODE='54000';
            END IF;
            INSERT INTO vervfy_b2.egress(id,owner,bytes) VALUES(gen_random_uuid(),actor,p_bytes);
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.reserve_track_object(
        p_id uuid,p_track text,p_size bigint,p_digest text,p_content_type text
    ) RETURNS uuid
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            IF NOT EXISTS(SELECT 1 FROM public.tracks WHERE user_id=actor AND id=p_track)
               OR p_track IS NULL OR length(p_track) NOT BETWEEN 1 AND 64 THEN
                RAISE EXCEPTION 'Track unavailable' USING ERRCODE='42501';
            END IF;
            PERFORM vervfy_b2.reserve_object(p_id,p_size,p_digest,p_content_type);
            INSERT INTO vervfy_b2.track_objects(owner,track_id,object_id) VALUES(actor,p_track,p_id);
            RETURN p_id;
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.get_track_object(p_track text)
        RETURNS TABLE(id uuid,owner text,size bigint,digest text,state text,version text,content_type text)
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text;
        BEGIN
            actor:=vervfy_b2.require_enabled_actor();
            RETURN QUERY SELECT o.id,o.owner,o.size,o.digest,o.state,o.version,o.content_type
              FROM vervfy_b2.track_objects t JOIN vervfy_b2.objects o ON o.id=t.object_id AND o.owner=t.owner
              WHERE t.owner=actor AND t.track_id=p_track AND o.state='ready';
        END $$""")
    op.execute("""CREATE FUNCTION vervfy_b2.guard_track_link() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
        BEGIN RAISE EXCEPTION 'B2 track references are retained and immutable' USING ERRCODE='55000'; END $$""")

    signatures = (
        "require_enabled_actor()",
        "reserve_object(uuid,bigint,text,text)",
        "mark_object_ready(uuid,text)",
        "get_object(uuid)",
        "inventory_match(uuid,bigint,text)",
        "charge_egress(bigint)",
        "reserve_track_object(uuid,text,bigint,text,text)",
        "get_track_object(text)",
    )
    for signature in signatures:
        name = "vervfy_b2." + signature
        op.execute(f"REVOKE ALL ON FUNCTION {name} FROM PUBLIC, app_runtime")
        if signature != "require_enabled_actor()":
            op.execute(f"GRANT EXECUTE ON FUNCTION {name} TO app_runtime")
    op.execute("RESET ROLE")
    # The migration principal owns track_objects and attaches the guard triggers.
    op.execute(
        "CREATE TRIGGER b2_track_link_immutable BEFORE UPDATE OR DELETE ON vervfy_b2.track_objects FOR EACH ROW EXECUTE FUNCTION vervfy_b2.guard_track_link()"
    )
    op.execute(
        "CREATE TRIGGER b2_track_link_no_truncate BEFORE TRUNCATE ON vervfy_b2.track_objects FOR EACH STATEMENT EXECUTE FUNCTION vervfy_b2.guard_track_link()"
    )
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_b2.guard_track_link() FROM PUBLIC, app_runtime"
    )
    op.execute("RESET ROLE")
    # Revoke the temporary grant as its grantor/schema owner.
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")
def downgrade():
    raise RuntimeError(
        "0037 is forward-only: retained storage references cannot be rolled back"
    )
