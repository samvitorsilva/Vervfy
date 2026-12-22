"""Guard completed recording claims from retries and release transitions."""

import re

import sqlalchemy as sa

from alembic import op

revision = "0047_recording_claim_guards"
down_revision = "0046_account_rls_remediation"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
APP_RUNTIME = "app_runtime"
FUNCTIONS = (
    "vervfy_storage.begin_recording_upload(text,text,text,double precision,text,bigint,text,text,text,bigint)",
    "vervfy_storage.release_recording_upload(text,uuid)",
)
FUNCTION_RESULTS = {
    FUNCTIONS[0]: (
        "TABLE(object_id uuid, object_path text, reservation_token uuid, "
        "lease_token uuid, provider_id text)"
    ),
    FUNCTIONS[1]: "void",
}


def _check_function_contract(bind):
    rows = bind.execute(
        sa.text("""
            SELECT requested.signature,
                   p.oid IS NOT NULL AS exists,
                   CASE WHEN p.oid IS NOT NULL
                        THEN pg_catalog.pg_get_userbyid(p.proowner) END AS owner,
                   COALESCE(p.prosecdef,false) AS security_definer,
                   p.proconfig,
                   CASE WHEN p.oid IS NOT NULL
                        THEN pg_catalog.pg_get_function_result(p.oid) END AS result,
                   COALESCE(p.proretset,false) AS returns_set,
                   p.provolatile,
                   language.lanname AS language
            FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
            LEFT JOIN LATERAL pg_catalog.to_regprocedure(requested.signature) proc
              ON true
            LEFT JOIN pg_catalog.pg_proc AS p ON p.oid=proc.oid
            LEFT JOIN pg_catalog.pg_language AS language ON language.oid=p.prolang
        """),
        {"signatures": list(FUNCTIONS)},
    ).all()
    if len(rows) != len(FUNCTIONS):
        raise RuntimeError("0047 could not resolve the expected function signatures")

    for row in rows:
        expected_result = re.sub(r"\s+", "", FUNCTION_RESULTS[row.signature])
        actual_result = re.sub(r"\s+", "", row.result or "")
        config = tuple(
            re.sub(r"\s+", "", setting) for setting in (row.proconfig or ())
        )
        if (
            not row.exists
            or row.owner != OWNER
            or not row.security_definer
            or config != ("search_path=pg_catalog,pg_temp",)
            or actual_result != expected_result
            or row.returns_set != (row.signature == FUNCTIONS[0])
            or row.provolatile != "v"
            or row.language != "plpgsql"
        ):
            raise RuntimeError(
                f"0047 function contract differs for {row.signature}"
            )

    acl_rows = bind.execute(
        sa.text("""
            SELECT requested.signature,
                   CASE WHEN acl.grantee=0 THEN 'PUBLIC'
                        ELSE grantee.rolname END AS grantee,
                   grantor.rolname AS grantor,
                   acl.privilege_type,
                   acl.is_grantable
            FROM unnest(CAST(:signatures AS text[])) AS requested(signature)
            JOIN LATERAL pg_catalog.to_regprocedure(requested.signature) proc
              ON true
            JOIN pg_catalog.pg_proc AS p ON p.oid=proc.oid
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    p.proacl,
                    pg_catalog.acldefault('f'::"char",p.proowner)
                )
            ) AS acl
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
        """),
        {"signatures": list(FUNCTIONS)},
    ).all()
    expected_acls = {
        (signature, grantee, OWNER, "EXECUTE", False)
        for signature in FUNCTIONS
        for grantee in (OWNER, APP_RUNTIME)
    }
    if {tuple(row) for row in acl_rows} != expected_acls:
        raise RuntimeError("0047 function ownership grants or ACLs are not exact")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        raise RuntimeError("0047 requires the public application schema")

    _check_function_contract(bind)
    op.execute(
        "GRANT CREATE ON SCHEMA vervfy_storage TO " + OWNER
    )
    op.execute("SET LOCAL ROLE " + OWNER)
    op.execute("""CREATE OR REPLACE FUNCTION vervfy_storage.begin_recording_upload(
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
            IF claim_row.state='complete' THEN
                RAISE EXCEPTION 'Duplicate recording' USING ERRCODE='23505';
            END IF;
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
          WHERE tenant_id=actor AND content_id=p_content
            AND state IN ('reserved','uploaded');
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Recording upload claim changed state' USING ERRCODE='55000';
        END IF;
        RETURN QUERY SELECT new_object,new_path,new_reservation,new_lease,p_provider;
    END $$""")
    op.execute("""CREATE OR REPLACE FUNCTION vervfy_storage.release_recording_upload(
        p_content text,p_lease uuid
    ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $$
    DECLARE actor text:=current_setting('app.current_user_id',true);
            claim_row vervfy_storage.recording_claims%ROWTYPE;
    BEGIN
        SELECT * INTO claim_row FROM vervfy_storage.recording_claims
          WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
        IF NOT FOUND
           OR p_lease IS NULL
           OR claim_row.lease_token IS DISTINCT FROM p_lease
           OR claim_row.state NOT IN ('reserved','uploaded') THEN
            RETURN;
        END IF;
        UPDATE vervfy_storage.recording_claims SET state='reserved',
            lease_token=NULL,lease_expires_at=NULL
          WHERE tenant_id=actor AND content_id=p_content
            AND state IN ('reserved','uploaded') AND lease_token=p_lease;
        IF NOT FOUND THEN RETURN; END IF;
        IF claim_row.provider_id='supabase' THEN
            UPDATE vervfy_storage.objects SET state='hold'
              WHERE id=claim_row.object_id AND tenant_id=actor
                AND reservation_token=claim_row.reservation_token
                AND state IN ('reserved','uploading');
            IF FOUND THEN PERFORM vervfy_storage._queue(claim_row.object_id,actor); END IF;
        END IF;
    END $$""")
    op.execute("RESET ROLE")
    op.execute("REVOKE CREATE ON SCHEMA vervfy_storage FROM " + OWNER)
    _check_function_contract(bind)


def downgrade():
    raise RuntimeError(
        "0047 is forward-only: completed recording claims must never be downgraded"
    )
