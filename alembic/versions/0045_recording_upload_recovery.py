"""Persist provider allocations and lease recording retries safely."""

import sqlalchemy as sa

from alembic import op

revision = "0045_recording_upload_recovery"
down_revision = "0044_b2_multi_account_inventory"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0045 requires the public application schema")

    op.execute("""ALTER TABLE vervfy_storage.recording_claims
        ADD COLUMN state text NOT NULL DEFAULT 'legacy'
            CHECK(state IN ('legacy','reserved','uploaded','complete')),
        ADD COLUMN provider_id text CHECK(provider_id IN ('supabase','b2')),
        ADD COLUMN object_id uuid,
        ADD COLUMN object_path text,
        ADD COLUMN reservation_token uuid,
        ADD COLUMN size_bytes bigint CHECK(size_bytes IS NULL OR size_bytes>0),
        ADD COLUMN sha256 text CHECK(sha256 IS NULL OR sha256 ~ '^[a-f0-9]{64}$'),
        ADD COLUMN content_type text,
        ADD COLUMN lease_token uuid,
        ADD COLUMN lease_expires_at timestamptz,
        ADD CONSTRAINT recording_claim_object_unique UNIQUE(provider_id,object_id),
        ADD CONSTRAINT recording_claim_allocation_check CHECK(
            (state='legacy' AND provider_id IS NULL AND object_id IS NULL
             AND object_path IS NULL AND reservation_token IS NULL
             AND size_bytes IS NULL AND sha256 IS NULL AND content_type IS NULL
             AND lease_token IS NULL AND lease_expires_at IS NULL)
            OR
            (state<>'legacy' AND provider_id IS NOT NULL AND object_id IS NOT NULL
             AND size_bytes IS NOT NULL AND sha256 IS NOT NULL
             AND content_type IS NOT NULL
             AND ((provider_id='supabase' AND object_path IS NOT NULL
                   AND reservation_token IS NOT NULL)
                  OR (provider_id='b2' AND object_path IS NULL
                      AND reservation_token IS NULL)))
        ),
        ADD CONSTRAINT recording_claim_lease_check CHECK(
            (lease_token IS NULL)=(lease_expires_at IS NULL)
        )""")
    op.execute("""GRANT UPDATE(
        state,provider_id,object_id,object_path,reservation_token,size_bytes,
        sha256,content_type,lease_token,lease_expires_at
    ) ON vervfy_storage.recording_claims TO """ + OWNER)
    op.execute("GRANT SELECT,INSERT ON vervfy_b2.objects TO " + OWNER)
    op.execute("GRANT CREATE ON SCHEMA vervfy_storage TO " + OWNER)
    op.execute("SET LOCAL ROLE " + OWNER)
    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_storage.claim_recording(text,text,text,double precision) FROM app_runtime"
    )

    op.execute("""CREATE FUNCTION vervfy_storage.begin_recording_upload(
        p_content text,p_title text,p_artist text,p_duration double precision,
        p_provider text,p_size bigint,p_sha256 text,p_content_type text,
        p_extension text,p_limit bigint
    ) RETURNS TABLE(
        object_id uuid,object_path text,reservation_token uuid,
        lease_token uuid,provider_id text
    ) LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE
        actor text:=current_setting('app.current_user_id',true);
        claim_row vervfy_storage.recording_claims%ROWTYPE;
        created boolean:=false;
        new_object uuid;
        new_path text;
        new_reservation uuid;
        new_lease uuid:=pg_catalog.gen_random_uuid();
        admitted record;
    BEGIN
        IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{1,32}$'
           OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor) THEN
            RAISE EXCEPTION 'Account context required' USING ERRCODE='42501';
        END IF;
        IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Recording upload requires READ COMMITTED' USING ERRCODE='55000';
        END IF;
        IF p_content IS NULL OR p_content !~ '^[a-f0-9]{64}$'
           OR p_title IS NULL OR p_artist IS NULL OR p_duration IS NULL
           OR p_duration<0 OR p_duration IN ('NaN'::float8,'Infinity'::float8)
           OR p_provider IS NULL OR p_provider NOT IN ('supabase','b2')
           OR p_size IS NULL OR p_size<=0
           OR p_sha256 IS NULL OR p_sha256 !~ '^[a-f0-9]{64}$'
           OR p_content_type IS NULL OR length(p_content_type)>128
           OR p_extension IS NULL OR p_extension !~ '^[a-z0-9]{1,5}$' THEN
            RAISE EXCEPTION 'Invalid recording upload' USING ERRCODE='22023';
        END IF;

        PERFORM pg_advisory_xact_lock(hashtextextended('recording-claim:'||actor,0));
        SELECT * INTO claim_row FROM vervfy_storage.recording_claims
          WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
        IF NOT FOUND THEN
            IF NOT vervfy_storage.claim_recording(
                p_content,p_title,p_artist,p_duration
            ) THEN
                RAISE EXCEPTION 'Duplicate recording' USING ERRCODE='23505';
            END IF;
            SELECT * INTO STRICT claim_row FROM vervfy_storage.recording_claims
              WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
            created:=true;
        ELSE
            IF (claim_row.title,claim_row.artist,claim_row.duration)
                 IS DISTINCT FROM (p_title,p_artist,p_duration) THEN
                RAISE EXCEPTION 'Recording claim metadata mismatch' USING ERRCODE='55000';
            END IF;
            IF claim_row.state='legacy' THEN
                RAISE EXCEPTION 'Legacy recording claim requires reconciliation' USING ERRCODE='55000';
            END IF;
            IF claim_row.provider_id IS DISTINCT FROM p_provider
               OR claim_row.size_bytes IS DISTINCT FROM p_size
               OR claim_row.sha256 IS DISTINCT FROM p_sha256
               OR claim_row.content_type IS DISTINCT FROM p_content_type THEN
                RAISE EXCEPTION 'Recording allocation requires reconciliation' USING ERRCODE='55000';
            END IF;
            IF claim_row.lease_expires_at>clock_timestamp() THEN
                RAISE EXCEPTION 'Recording upload is already in progress' USING ERRCODE='55P03';
            END IF;
            new_object:=claim_row.object_id;
            new_path:=claim_row.object_path;
            new_reservation:=claim_row.reservation_token;
        END IF;

        IF created THEN
            IF p_provider='supabase' THEN
                SELECT r.object_id,r.object_path,r.upload_token
                  INTO STRICT admitted
                  FROM vervfy_storage.reserve_sized_object(
                    'audio',p_extension,p_size,p_limit
                  ) r;
                new_object:=admitted.object_id;
                new_path:=admitted.object_path;
                new_reservation:=admitted.upload_token;
                PERFORM vervfy_storage.request_cleanup(new_object);
            ELSE
                new_object:=pg_catalog.gen_random_uuid();
                PERFORM vervfy_b2.reserve_object(
                    new_object,p_size,p_sha256,p_content_type
                );
            END IF;
            UPDATE vervfy_storage.recording_claims SET
                state='reserved',provider_id=p_provider,object_id=new_object,
                object_path=new_path,reservation_token=new_reservation,
                size_bytes=p_size,sha256=p_sha256,content_type=p_content_type
              WHERE tenant_id=actor AND content_id=p_content;
        END IF;

        UPDATE vervfy_storage.recording_claims SET
            lease_token=new_lease,
            lease_expires_at=clock_timestamp()+interval '5 minutes'
          WHERE tenant_id=actor AND content_id=p_content;
        RETURN QUERY SELECT new_object,new_path,new_reservation,new_lease,p_provider;
    END $$""")

    op.execute("""CREATE FUNCTION vervfy_storage.prepare_recording_upload(
        p_content text,p_lease uuid
    ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE actor text:=current_setting('app.current_user_id',true);
            claim_row vervfy_storage.recording_claims%ROWTYPE;
            obj vervfy_storage.objects%ROWTYPE;
    BEGIN
        SELECT * INTO STRICT claim_row FROM vervfy_storage.recording_claims
          WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
        IF claim_row.lease_token IS DISTINCT FROM p_lease
           OR claim_row.lease_expires_at<=clock_timestamp()
           OR claim_row.state NOT IN ('reserved','uploaded') THEN
            RAISE EXCEPTION 'Recording upload lease denied' USING ERRCODE='42501';
        END IF;
        IF claim_row.provider_id='supabase' THEN
            SELECT * INTO STRICT obj FROM vervfy_storage.objects
              WHERE id=claim_row.object_id FOR UPDATE;
            IF obj.tenant_id IS DISTINCT FROM actor OR obj.path IS DISTINCT FROM claim_row.object_path
               OR obj.reservation_token IS DISTINCT FROM claim_row.reservation_token
               OR obj.classification<>'managed' OR obj.kind<>'audio'
               OR obj.state NOT IN ('reserved','uploading','hold','ready') THEN
                RAISE EXCEPTION 'Storage allocation requires reconciliation' USING ERRCODE='55000';
            END IF;
            IF obj.state IN ('reserved','hold') THEN
                UPDATE vervfy_storage.objects SET state='uploading'
                  WHERE id=claim_row.object_id;
            END IF;
        ELSIF claim_row.provider_id='b2' THEN
            IF NOT EXISTS(SELECT 1 FROM vervfy_b2.objects
                WHERE id=claim_row.object_id AND owner=actor
                  AND size=claim_row.size_bytes AND digest=claim_row.sha256
                  AND content_type=claim_row.content_type AND state IN ('held','ready')) THEN
                RAISE EXCEPTION 'B2 allocation requires reconciliation' USING ERRCODE='55000';
            END IF;
        ELSE
            RAISE EXCEPTION 'Recording provider unavailable' USING ERRCODE='55000';
        END IF;
    END $$""")

    op.execute("""CREATE FUNCTION vervfy_storage.complete_recording_storage(
        p_content text,p_lease uuid
    ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE actor text:=current_setting('app.current_user_id',true);
            claim_row vervfy_storage.recording_claims%ROWTYPE;
            obj vervfy_storage.objects%ROWTYPE;
    BEGIN
        SELECT * INTO STRICT claim_row FROM vervfy_storage.recording_claims
          WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
        IF claim_row.lease_token IS DISTINCT FROM p_lease
           OR claim_row.lease_expires_at<=clock_timestamp() THEN
            RAISE EXCEPTION 'Recording upload lease denied' USING ERRCODE='42501';
        END IF;
        IF claim_row.provider_id='supabase' THEN
            SELECT * INTO STRICT obj FROM vervfy_storage.objects
              WHERE id=claim_row.object_id FOR UPDATE;
            IF obj.tenant_id IS DISTINCT FROM actor OR obj.path IS DISTINCT FROM claim_row.object_path
               OR obj.reservation_token IS DISTINCT FROM claim_row.reservation_token THEN
                RAISE EXCEPTION 'Storage allocation requires reconciliation' USING ERRCODE='55000';
            END IF;
            IF obj.state='uploading' THEN
                UPDATE vervfy_storage.objects SET state='ready',upload_verified=true
                  WHERE id=claim_row.object_id;
            ELSIF obj.state<>'ready' OR NOT obj.upload_verified THEN
                RAISE EXCEPTION 'Storage upload is not verified' USING ERRCODE='55000';
            END IF;
        ELSIF claim_row.provider_id='b2' THEN
            IF NOT EXISTS(SELECT 1 FROM vervfy_b2.objects
                WHERE id=claim_row.object_id AND owner=actor
                  AND size=claim_row.size_bytes AND digest=claim_row.sha256
                  AND content_type=claim_row.content_type AND state='ready'
                  AND version IS NOT NULL AND version<>'null') THEN
                RAISE EXCEPTION 'B2 upload is not verified' USING ERRCODE='55000';
            END IF;
        END IF;
        UPDATE vervfy_storage.recording_claims SET state='uploaded'
          WHERE tenant_id=actor AND content_id=p_content;
    END $$""")

    op.execute("""CREATE FUNCTION vervfy_storage.release_recording_upload(
        p_content text,p_lease uuid
    ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE actor text:=current_setting('app.current_user_id',true);
            claim_row vervfy_storage.recording_claims%ROWTYPE;
    BEGIN
        SELECT * INTO claim_row FROM vervfy_storage.recording_claims
          WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
        IF NOT FOUND OR claim_row.lease_token IS DISTINCT FROM p_lease THEN RETURN; END IF;
        IF claim_row.provider_id='supabase' THEN
            UPDATE vervfy_storage.objects SET state='hold'
              WHERE id=claim_row.object_id AND tenant_id=actor
                AND reservation_token=claim_row.reservation_token
                AND state IN ('reserved','uploading');
            IF FOUND THEN PERFORM vervfy_storage._queue(claim_row.object_id,actor); END IF;
        END IF;
        UPDATE vervfy_storage.recording_claims SET state='reserved',
            lease_token=NULL,lease_expires_at=NULL
          WHERE tenant_id=actor AND content_id=p_content;
    END $$""")

    op.execute("""CREATE FUNCTION vervfy_storage.finalize_recording_upload(
        p_content text,p_lease uuid
    ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE actor text:=current_setting('app.current_user_id',true);
            claim_row vervfy_storage.recording_claims%ROWTYPE;
    BEGIN
        SELECT * INTO STRICT claim_row FROM vervfy_storage.recording_claims
          WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
        IF claim_row.lease_token IS DISTINCT FROM p_lease
           OR claim_row.lease_expires_at<=clock_timestamp()
           OR claim_row.state<>'uploaded'
           OR NOT EXISTS(SELECT 1 FROM public.tracks
               WHERE user_id=actor AND id=p_content) THEN
            RAISE EXCEPTION 'Recording upload cannot be finalized' USING ERRCODE='42501';
        END IF;
        IF claim_row.provider_id='supabase' AND NOT EXISTS(
            SELECT 1 FROM vervfy_storage.objects WHERE id=claim_row.object_id
              AND tenant_id=actor AND path=claim_row.object_path
              AND state IN ('ready','live') AND upload_verified
        ) THEN
            RAISE EXCEPTION 'Storage reference is not ready' USING ERRCODE='55000';
        ELSIF claim_row.provider_id='b2' AND NOT EXISTS(
            SELECT 1 FROM vervfy_b2.objects WHERE id=claim_row.object_id
              AND owner=actor AND state='ready' AND digest=claim_row.sha256
        ) THEN
            RAISE EXCEPTION 'B2 reference is not ready' USING ERRCODE='55000';
        END IF;
        UPDATE vervfy_storage.recording_claims SET state='complete',
            lease_token=NULL,lease_expires_at=NULL
          WHERE tenant_id=actor AND content_id=p_content;
    END $$""")

    for signature in (
        "begin_recording_upload(text,text,text,double precision,text,bigint,text,text,text,bigint)",
        "prepare_recording_upload(text,uuid)",
        "complete_recording_storage(text,uuid)",
        "release_recording_upload(text,uuid)",
        "finalize_recording_upload(text,uuid)",
    ):
        op.execute(
            "REVOKE ALL ON FUNCTION vervfy_storage." + signature + " FROM PUBLIC"
        )
        op.execute(
            "GRANT EXECUTE ON FUNCTION vervfy_storage." + signature + " TO app_runtime"
        )
    op.execute("RESET ROLE")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_storage FROM " + OWNER)


def downgrade():
    raise RuntimeError(
        "0045 is forward-only: recording allocation references and leases must survive"
    )
