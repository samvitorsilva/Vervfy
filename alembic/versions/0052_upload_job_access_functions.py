"""Replace direct upload-job access with tenant- and lease-scoped routines."""

import sqlalchemy as sa

from alembic import op

revision = "0052_upload_job_access"
down_revision = "0051_supabase_upload_recon"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
WORKER = "storage_cleanup_worker"
APP_RUNTIME = "app_runtime"
EXPOSED = ("anon", "authenticated", "service_role")
SCHEMA = "vervfy_storage"

API_FUNCTIONS = (
    "vervfy_storage.create_upload_job(text,text,text,double precision)",
    "vervfy_storage.get_upload_job_status(text)",
)
WORKER_FUNCTIONS = (
    "vervfy_storage.get_claimed_upload_job(text,text,uuid,uuid,text)",
    "vervfy_storage.validate_upload_job_claim(text,text,uuid,uuid)",
    "vervfy_storage.complete_upload_job(text,text,uuid,uuid,text,uuid)",
    "vervfy_storage.set_upload_job_artwork_error(text,text,uuid,uuid,text,text)",
    "vervfy_storage.finish_upload_job_artwork(text,text,uuid,uuid,text,bytea)",
    "vervfy_storage.record_upload_job_failure(text,text,uuid,uuid,integer)",
)


def _validate_contract(bind):
    row = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_userbyid(relation.relowner),
                   relation.relrowsecurity,relation.relforcerowsecurity,
                   pg_catalog.has_table_privilege(
                       'storage_cleanup_worker','public.upload_jobs',
                       'SELECT,INSERT,UPDATE,DELETE'
                   ) AS worker_table_access,
                   pg_catalog.has_any_column_privilege(
                       'storage_cleanup_worker','public.upload_jobs',
                       'SELECT,INSERT,UPDATE'
                   ) AS worker_column_access
            FROM pg_catalog.pg_class AS relation
            WHERE relation.oid='public.upload_jobs'::regclass
        """)
    ).one()
    if (
        row[0] != bind.exec_driver_sql("SELECT current_user").scalar_one()
        or not row.relrowsecurity
        or not row.relforcerowsecurity
    ):
        raise RuntimeError("0052 requires enabled and forced upload_jobs RLS")
    if row.worker_table_access or row.worker_column_access:
        raise RuntimeError("storage_cleanup_worker must not have direct upload_jobs access")
    if bind.execute(
        sa.text("""
            SELECT EXISTS(
                SELECT 1 FROM pg_catalog.pg_policy
                WHERE polrelid='public.upload_jobs'::regclass
                  AND polname='upload_jobs_tenant_isolation'
            )
        """)
    ).scalar_one() is not True:
        raise RuntimeError("0052 requires the existing upload_jobs tenant policy")

    roles = bind.execute(
        sa.text("""
            SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolbypassrls,
                   rolcreatedb,rolcreaterole,rolreplication
            FROM pg_catalog.pg_roles
            WHERE rolname IN (:owner,:worker,:runtime)
        """),
        {"owner": OWNER, "worker": WORKER, "runtime": APP_RUNTIME},
    ).mappings().all()
    by_name = {role["rolname"]: role for role in roles}
    expected = {
        OWNER: (False, False, False, False, False, False, False),
        WORKER: (True, False, False, False, False, False, False),
    }
    for role, facts in expected.items():
        actual = by_name.get(role)
        if actual is None or tuple(actual[key] for key in (
            "rolcanlogin", "rolinherit", "rolsuper", "rolbypassrls",
            "rolcreatedb", "rolcreaterole", "rolreplication",
        )) != facts:
            raise RuntimeError(f"0052 requires the reviewed {role} role attributes")
    if by_name.get(APP_RUNTIME) is None:
        raise RuntimeError("0052 requires app_runtime")

    functions = bind.execute(
        sa.text("""
            SELECT signature::regprocedure::text AS signature,
                   pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                   function.prosecdef,function.proconfig,
                   pg_catalog.has_function_privilege(
                       'storage_cleanup_worker',function.oid,'EXECUTE'
                   ) AS worker_execute,
                   pg_catalog.has_function_privilege(
                       'app_runtime',function.oid,'EXECUTE'
                   ) AS runtime_execute
            FROM unnest(CAST(:signatures AS regprocedure[])) AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function ON function.oid=wanted.signature
        """),
        {"signatures": [
            "vervfy_storage.claim_upload_job(integer,integer)",
            "vervfy_storage.renew_upload_job_lease(text,text,uuid,integer)",
            "vervfy_storage.release_upload_job_lease(text,text,uuid)",
        ]},
    ).mappings().all()
    if len(functions) != 3 or any(
        row["owner"] != OWNER
        or not row["prosecdef"]
        or tuple(row["proconfig"] or ()) != ("search_path=pg_catalog, pg_temp",)
        or not row["worker_execute"]
        or row["runtime_execute"]
        for row in functions
    ):
        raise RuntimeError("0052 requires the existing restricted queue-function grants")


def _revoke_runtime_table_access(bind):
    op.execute("REVOKE ALL PRIVILEGES ON TABLE public.upload_jobs FROM app_runtime")
    columns = bind.execute(
        sa.text("""
            SELECT attribute.attname
            FROM pg_catalog.pg_attribute AS attribute
            WHERE attribute.attrelid='public.upload_jobs'::regclass
              AND attribute.attnum>0 AND NOT attribute.attisdropped
            ORDER BY attribute.attnum
        """)
    ).scalars().all()
    quote = bind.dialect.identifier_preparer.quote
    for column in columns:
        name = quote(column)
        op.execute(
            "REVOKE SELECT (" + name + "), INSERT (" + name + "), "
            "UPDATE (" + name + "), REFERENCES (" + name + ") "
            "ON TABLE public.upload_jobs FROM app_runtime"
        )


def _create_functions(bind):
    op.execute(f"GRANT CREATE ON SCHEMA {SCHEMA} TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE FUNCTION vervfy_storage.create_upload_job(
            p_id text,p_filename text,p_storage_path text,p_created_at double precision
        ) RETURNS text
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
        BEGIN
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{1,32}$'
               OR p_id IS NULL OR p_id !~ '^[A-Za-z0-9_-]{1,32}$'
               OR p_filename IS NULL OR length(p_filename) NOT BETWEEN 1 AND 512
               OR p_storage_path IS NULL
               OR length(p_storage_path) NOT BETWEEN 1 AND 600
               OR p_created_at IS NULL
               OR p_created_at NOT BETWEEN 0 AND 1000000000000
               OR NOT EXISTS(
                    SELECT 1 FROM public.users AS account WHERE account.id=actor
               )
               OR NOT EXISTS(
                    SELECT 1 FROM vervfy_storage.objects AS object
                    WHERE object.tenant_id=actor
                      AND object.path=p_storage_path
                      AND object.kind='staged-audio'
                      AND object.classification='managed'
                      AND object.state='ready'
                      AND object.upload_verified
               ) THEN
                RAISE EXCEPTION 'Invalid tenant upload job'
                    USING ERRCODE='42501';
            END IF;
            INSERT INTO public.upload_jobs(
                id,user_id,filename,storage_path,created_at,status
            ) VALUES (
                p_id,actor,p_filename,p_storage_path,p_created_at,'pending'
            );
            RETURN p_id;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.get_upload_job_status(p_id text)
        RETURNS TABLE(id text,status text,error text,attempts integer,track_id text)
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
        BEGIN
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{1,32}$'
               OR p_id IS NULL THEN
                RAISE EXCEPTION 'Invalid tenant upload job lookup'
                    USING ERRCODE='42501';
            END IF;
            RETURN QUERY
            SELECT job.id::text,job.status::text,job.error::text,
                   job.attempts,job.track_id::text
            FROM public.upload_jobs AS job
            WHERE job.id=p_id AND job.user_id=actor;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.get_claimed_upload_job(
            p_job_id text,p_user_id text,p_lease_token uuid,
            p_processing_token uuid,p_expected_status text
        ) RETURNS TABLE(
            job_id text,user_id text,filename text,storage_path text,track_id text,
            status text,error text,attempts integer,artwork_attempts integer,
            processing_token uuid,queue_lease_token uuid,
            queue_lease_expires_at double precision,retry_not_before double precision,
            cover_data bytea
        )
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
        BEGIN
            IF actor IS NULL OR actor<>p_user_id
               OR p_lease_token IS NULL
               OR p_expected_status NOT IN ('processing','completed') THEN
                RAISE EXCEPTION 'Invalid upload-worker claim'
                    USING ERRCODE='42501';
            END IF;
            RETURN QUERY
            SELECT job.id::text,job.user_id::text,job.filename::text,
                   job.storage_path::text,job.track_id::text,
                   job.status::text,job.error::text,
                   job.attempts,job.artwork_attempts,
                   job.processing_token,job.queue_lease_token,
                   job.queue_lease_expires_at,job.retry_not_before,job.cover_data
            FROM public.upload_jobs AS job
            WHERE job.id=p_job_id AND job.user_id=actor
              AND job.status=p_expected_status
              AND job.queue_lease_token=p_lease_token
              AND job.queue_lease_expires_at>
                  extract(epoch FROM clock_timestamp())
              AND (job.status='completed'
                   OR job.processing_token IS NOT DISTINCT FROM p_processing_token)
            FOR UPDATE;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.validate_upload_job_claim(
            p_job_id text,p_user_id text,p_lease_token uuid,p_processing_token uuid
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
        BEGIN
            IF actor IS NULL OR actor<>p_user_id OR p_lease_token IS NULL THEN
                RETURN false;
            END IF;
            RETURN EXISTS(
                SELECT 1 FROM public.upload_jobs AS job
                WHERE job.id=p_job_id AND job.user_id=actor
                  AND job.status='processing'
                  AND job.queue_lease_token=p_lease_token
                  AND job.queue_lease_expires_at>
                      extract(epoch FROM clock_timestamp())
                  AND job.processing_token IS NOT DISTINCT FROM p_processing_token
            );
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.complete_upload_job(
            p_job_id text,p_user_id text,p_lease_token uuid,
            p_processing_token uuid,p_track_id text,p_artwork_fence uuid
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
        BEGIN
            IF actor IS NULL OR actor<>p_user_id
               OR p_lease_token IS NULL OR p_track_id IS NULL THEN
                RETURN false;
            END IF;
            UPDATE public.upload_jobs AS job
            SET status='completed',
                track_id=p_track_id,
                storage_path=NULL,
                processing_token=CASE
                    WHEN job.cover_data IS NOT NULL
                    THEN p_artwork_fence ELSE job.processing_token END
            WHERE job.id=p_job_id AND job.user_id=actor
              AND job.status='processing'
              AND job.queue_lease_token=p_lease_token
              AND job.queue_lease_expires_at>
                  extract(epoch FROM clock_timestamp())
              AND job.processing_token IS NOT DISTINCT FROM p_processing_token;
            IF NOT FOUND THEN RETURN false; END IF;
            IF NOT EXISTS(
                SELECT 1 FROM public.tracks AS track
                WHERE track.id=p_track_id AND track.user_id=actor
            ) THEN
                RAISE EXCEPTION 'Upload completion track is not owned by tenant'
                    USING ERRCODE='42501';
            END IF;
            RETURN true;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.set_upload_job_artwork_error(
            p_job_id text,p_user_id text,p_lease_token uuid,
            p_processing_token uuid,p_track_id text,p_error_code text
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
                error_message text;
        BEGIN
            IF actor IS NULL OR actor<>p_user_id OR p_lease_token IS NULL THEN
                RETURN false;
            END IF;
            error_message:=CASE p_error_code
                WHEN 'track_changed_initial'
                    THEN 'Artwork held: track changed or ownership is uncertain; original retained.'
                WHEN 'track_changed_final'
                    THEN 'Artwork held: track changed; original retained.'
                WHEN 'decode_failed'
                    THEN 'Artwork held: source could not be decoded; original retained.'
                ELSE NULL
            END;
            IF error_message IS NULL THEN
                RAISE EXCEPTION 'Invalid upload artwork error'
                    USING ERRCODE='22023';
            END IF;
            UPDATE public.upload_jobs AS job
            SET error=error_message
            WHERE job.id=p_job_id AND job.user_id=actor
              AND job.status='completed' AND job.cover_data IS NOT NULL
              AND job.track_id=p_track_id
              AND job.queue_lease_token=p_lease_token
              AND job.queue_lease_expires_at>
                  extract(epoch FROM clock_timestamp())
              AND job.processing_token IS NOT DISTINCT FROM p_processing_token;
            RETURN FOUND;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.finish_upload_job_artwork(
            p_job_id text,p_user_id text,p_lease_token uuid,
            p_processing_token uuid,p_track_id text,p_cover_data bytea
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
        BEGIN
            IF actor IS NULL OR actor<>p_user_id OR p_lease_token IS NULL
               OR p_cover_data IS NULL THEN
                RETURN false;
            END IF;
            UPDATE public.upload_jobs AS job
            SET cover_data=NULL,processing_token=NULL,error=NULL
            WHERE job.id=p_job_id AND job.user_id=actor
              AND job.status='completed' AND job.track_id=p_track_id
              AND job.cover_data=p_cover_data
              AND job.queue_lease_token=p_lease_token
              AND job.queue_lease_expires_at>
                  extract(epoch FROM clock_timestamp())
              AND job.processing_token IS NOT DISTINCT FROM p_processing_token;
            RETURN FOUND;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage.record_upload_job_failure(
            p_job_id text,p_user_id text,p_lease_token uuid,
            p_processing_token uuid,p_max_attempts integer
        ) RETURNS text
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=nullif(current_setting('app.current_user_id',true),'');
                current_job public.upload_jobs%ROWTYPE;
                attempts_used integer;
                retry_deadline double precision;
        BEGIN
            IF actor IS NULL OR actor<>p_user_id OR p_lease_token IS NULL
               OR p_max_attempts IS NULL OR p_max_attempts NOT BETWEEN 1 AND 10 THEN
                RETURN 'stale';
            END IF;
            SELECT * INTO current_job
            FROM public.upload_jobs AS job
            WHERE job.id=p_job_id AND job.user_id=actor
              AND job.queue_lease_token=p_lease_token
              AND job.queue_lease_expires_at>
                  extract(epoch FROM clock_timestamp())
              AND (
                  (job.status='processing'
                   AND job.processing_token IS NOT DISTINCT FROM p_processing_token)
                  OR (job.status='completed' AND job.cover_data IS NOT NULL)
              )
            FOR UPDATE;
            IF NOT FOUND THEN RETURN 'stale'; END IF;

            IF current_job.status='completed' AND current_job.cover_data IS NOT NULL THEN
                attempts_used:=current_job.artwork_attempts;
                retry_deadline:=extract(epoch FROM clock_timestamp())
                    + least(900.0,30.0*power(2.0,greatest(0,attempts_used-1)))
                    * (0.5+random()*0.5);
                UPDATE public.upload_jobs AS job SET
                    error='Artwork processing will retry after bounded backoff; original retained.',
                    retry_not_before=retry_deadline,
                    queue_lease_token=NULL,
                    queue_lease_expires_at=NULL
                WHERE job.id=p_job_id AND job.user_id=actor;
                RETURN 'artwork_retry';
            END IF;

            IF current_job.status<>'processing' THEN RETURN 'stale'; END IF;
            IF current_job.attempts<p_max_attempts THEN
                attempts_used:=current_job.attempts;
                retry_deadline:=extract(epoch FROM clock_timestamp())
                    + least(900.0,30.0*power(2.0,greatest(0,attempts_used-1)))
                    * (0.5+random()*0.5);
                UPDATE public.upload_jobs AS job SET
                    error='Upload processing will retry after bounded backoff.',
                    retry_not_before=retry_deadline,
                    queue_lease_token=NULL,
                    queue_lease_expires_at=NULL
                WHERE job.id=p_job_id AND job.user_id=actor;
                RETURN 'retry';
            END IF;

            UPDATE public.upload_jobs AS job SET
                status='failed',
                processing_token=NULL,
                queue_lease_token=NULL,
                queue_lease_expires_at=NULL,
                retry_not_before=NULL,
                error='Upload processing failed; source retained for review.'
            WHERE job.id=p_job_id AND job.user_id=actor;
            RETURN 'failed';
        END
        $$
    """)
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER}")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0052 requires the public application schema")
    _validate_contract(bind)

    op.execute("""
        GRANT SELECT(filename,storage_path,track_id)
        ON public.upload_jobs TO vervfy_storage_lifecycle_owner
    """)
    op.execute("""
        GRANT INSERT(id,user_id,filename,storage_path,created_at,status)
        ON public.upload_jobs TO vervfy_storage_lifecycle_owner
    """)
    op.execute("""
        GRANT UPDATE(storage_path,track_id,cover_data)
        ON public.upload_jobs TO vervfy_storage_lifecycle_owner
    """)
    _revoke_runtime_table_access(bind)
    _create_functions(bind)

    op.execute(f"SET LOCAL ROLE {OWNER}")
    for signature in API_FUNCTIONS:
        op.execute(
            f"REVOKE ALL ON FUNCTION {signature} FROM "
            "PUBLIC,storage_cleanup_worker,vervfy_storage_cleanup,"
            "anon,authenticated,service_role"
        )
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO app_runtime")
    for signature in WORKER_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC,anon,authenticated,service_role")
        op.execute(
            f"GRANT EXECUTE ON FUNCTION {signature} "
            "TO app_runtime,storage_cleanup_worker"
        )
    op.execute("RESET ROLE")

    api_access = bind.execute(
        sa.text("""
            SELECT signature::regprocedure::text AS signature,
                   function.proacl,
                   pg_catalog.has_function_privilege(
                       'app_runtime',signature,'EXECUTE'
                   ) AS runtime_execute,
                   pg_catalog.has_function_privilege(
                       'storage_cleanup_worker',signature,'EXECUTE'
                   ) AS worker_execute,
                   pg_catalog.has_function_privilege(
                       'vervfy_storage_cleanup',signature,'EXECUTE'
                   ) AS cleanup_execute
            FROM unnest(CAST(:signatures AS regprocedure[])) AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function ON function.oid=signature
        """),
        {"signatures": list(API_FUNCTIONS)},
    ).mappings().all()
    if len(api_access) != len(API_FUNCTIONS) or any(
        not row["runtime_execute"]
        or row["worker_execute"]
        or row["cleanup_execute"]
        for row in api_access
    ):
        raise RuntimeError(
            "0052 API upload-job routines must be runtime-only: "
            f"{[dict(row) for row in api_access]!r}"
        )

    worker_access = bind.execute(
        sa.text("""
            SELECT signature::regprocedure::text AS signature,
                   pg_catalog.has_function_privilege(
                       'app_runtime',signature,'EXECUTE'
                   ) AS runtime_execute,
                   pg_catalog.has_function_privilege(
                       'storage_cleanup_worker',signature,'EXECUTE'
                   ) AS worker_execute,
                   pg_catalog.has_function_privilege(
                       'vervfy_storage_cleanup',signature,'EXECUTE'
                   ) AS cleanup_execute
            FROM unnest(CAST(:signatures AS regprocedure[])) AS wanted(signature)
        """),
        {"signatures": list(WORKER_FUNCTIONS)},
    ).mappings().all()
    if len(worker_access) != len(WORKER_FUNCTIONS) or any(
        not row["runtime_execute"]
        or not row["worker_execute"]
        or row["cleanup_execute"]
        for row in worker_access
    ):
        raise RuntimeError(
            "0052 worker upload-job routines must be limited to runtime and worker roles"
        )

    access = bind.execute(
        sa.text("""
            SELECT pg_catalog.has_table_privilege(
                       'app_runtime','public.upload_jobs','SELECT,INSERT,UPDATE,DELETE'
                   ) AS runtime_table_access,
                   pg_catalog.has_any_column_privilege(
                       'app_runtime','public.upload_jobs','SELECT,INSERT,UPDATE'
                   ) AS runtime_column_access,
                   pg_catalog.has_table_privilege(
                       'storage_cleanup_worker','public.upload_jobs',
                       'SELECT,INSERT,UPDATE,DELETE'
                   ) AS worker_table_access,
                   pg_catalog.has_any_column_privilege(
                       'storage_cleanup_worker','public.upload_jobs',
                       'SELECT,INSERT,UPDATE'
                   ) AS worker_column_access
        """)
    ).one()
    if any(access):
        raise RuntimeError("0052 left direct upload_jobs table or column privileges")


def downgrade():
    raise RuntimeError(
        "0052 is forward-only; upload-job access must remain behind guarded routines"
    )
