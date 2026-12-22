"""Raise retained per-user storage to 1 GiB without changing existing objects."""

from alembic import op

revision = "0041_user_storage_quota"
down_revision = "0040_atomic_artwork_tombstones"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # This only raises admission ceilings. It neither rewrites object rows nor
    # changes provider enablement, cleanup state, credentials, or references.
    op.execute("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    op.execute(
        "UPDATE vervfy_storage.quota_policy "
        "SET tenant_limit_bytes=GREATEST(tenant_limit_bytes,1073741824) WHERE id=1"
    )
    op.execute("RESET ROLE")
    op.execute("ALTER TABLE vervfy_b2.policy DROP CONSTRAINT policy_tenant_limit_check")
    op.execute(
        "ALTER TABLE vervfy_b2.policy ADD CONSTRAINT policy_tenant_limit_check "
        "CHECK(tenant_limit BETWEEN 1 AND 1073741824)"
    )
    op.execute(
        "UPDATE vervfy_b2.policy "
        "SET tenant_limit=GREATEST(tenant_limit,1073741824) WHERE id=1"
    )

    op.execute("""CREATE TABLE vervfy_storage.recording_claims (
        tenant_id text NOT NULL, content_id text NOT NULL,
        title text NOT NULL, artist text NOT NULL, duration double precision NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(tenant_id,content_id)
    )""")
    op.execute("ALTER TABLE vervfy_storage.recording_claims ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vervfy_storage.recording_claims FORCE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON vervfy_storage.recording_claims FROM PUBLIC, app_runtime")
    op.execute("GRANT SELECT,INSERT ON vervfy_storage.recording_claims TO vervfy_storage_lifecycle_owner")
    op.execute("CREATE POLICY claims_owner ON vervfy_storage.recording_claims TO vervfy_storage_lifecycle_owner USING(true) WITH CHECK(true)")
    op.execute("""CREATE FUNCTION vervfy_storage.claim_recording(
        p_content text,p_title text,p_artist text,p_duration double precision
    ) RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE actor text:=current_setting('app.current_user_id',true);
    BEGIN
      IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{1,32}$'
         OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor) THEN
        RAISE EXCEPTION 'Account context required' USING ERRCODE='42501';
      END IF;
      IF current_setting('transaction_isolation')<>'read committed' THEN
        RAISE EXCEPTION 'Claims require READ COMMITTED' USING ERRCODE='55000';
      END IF;
      IF p_content IS NULL OR length(p_content)<>64 OR p_title IS NULL
         OR p_artist IS NULL OR p_duration IS NULL OR p_duration<0
         OR p_duration IN ('NaN'::float8,'Infinity'::float8) THEN
        RAISE EXCEPTION 'Invalid recording claim' USING ERRCODE='22023';
      END IF;
      -- Serialize overlapping duration windows, not just exact content hashes.
      PERFORM pg_advisory_xact_lock(hashtextextended('recording-claim:'||actor,0));
      IF EXISTS(SELECT 1 FROM vervfy_storage.recording_claims
        WHERE tenant_id=actor AND (content_id=p_content OR
          (title=p_title AND artist=p_artist AND duration>0 AND p_duration>0
           AND abs(duration-p_duration)<=2))) THEN RETURN false; END IF;
      INSERT INTO vervfy_storage.recording_claims(tenant_id,content_id,title,artist,duration)
        VALUES(actor,p_content,p_title,p_artist,p_duration);
      RETURN true;
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION vervfy_storage.claim_recording(text,text,text,double precision) FROM PUBLIC")
    op.execute("GRANT CREATE ON SCHEMA vervfy_storage TO vervfy_storage_lifecycle_owner")
    op.execute("ALTER FUNCTION vervfy_storage.claim_recording(text,text,text,double precision) OWNER TO vervfy_storage_lifecycle_owner")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_storage FROM vervfy_storage_lifecycle_owner")
    op.execute("SET LOCAL ROLE vervfy_storage_lifecycle_owner")
    op.execute("GRANT EXECUTE ON FUNCTION vervfy_storage.claim_recording(text,text,text,double precision) TO app_runtime")
    op.execute("RESET ROLE")


def downgrade():
    raise RuntimeError(
        "0041 is forward-only: retained allocations may now exceed the old ceiling"
    )
