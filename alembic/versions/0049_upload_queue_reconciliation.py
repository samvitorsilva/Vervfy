"""Use PostgreSQL leases to recover and claim durable upload jobs."""

import sqlalchemy as sa

from alembic import op

revision = "0049_upload_queue_reconciliation"
down_revision = "0048_track_cover_cache_reader"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
WORKER = "storage_cleanup_worker"
SCHEMA = "vervfy_storage"
FUNCTIONS = (
    f"{SCHEMA}.claim_upload_job(integer,integer)",
    f"{SCHEMA}.renew_upload_job_lease(text,text,uuid,integer)",
    f"{SCHEMA}.release_upload_job_lease(text,text,uuid)",
)
APP_ROLES = ("app_runtime", "anon", "authenticated", "service_role")


def _validate_roles(bind):
    rows = (
        bind.execute(
            sa.text("""
            SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolbypassrls,
                   rolcreatedb,rolcreaterole,rolreplication
            FROM pg_catalog.pg_roles
            WHERE rolname IN (:owner,:worker)
        """),
            {"owner": OWNER, "worker": WORKER},
        )
        .mappings()
        .all()
    )
    roles = {row["rolname"]: row for row in rows}
    owner = roles.get(OWNER)
    worker = roles.get(WORKER)
    role_columns = (
        "rolcanlogin",
        "rolinherit",
        "rolsuper",
        "rolbypassrls",
        "rolcreatedb",
        "rolcreaterole",
        "rolreplication",
    )
    owner_facts = tuple(owner[name] for name in role_columns) if owner else None
    worker_facts = tuple(worker[name] for name in role_columns) if worker else None
    if owner_facts != (False, False, False, False, False, False, False):
        raise RuntimeError(
            f"Provision {OWNER} as NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS "
            "NOCREATEDB NOCREATEROLE NOREPLICATION"
        )
    if worker_facts != (True, False, False, False, False, False, False):
        raise RuntimeError(
            f"Provision {WORKER} as LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS "
            "NOCREATEDB NOCREATEROLE NOREPLICATION"
        )
    if (
        bind.execute(
            sa.text("SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')"),
            {"owner": OWNER},
        ).scalar_one()
        is not True
    ):
        raise RuntimeError(f"Migration login must be able to SET ROLE {OWNER}")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0049 requires the public application schema")
    _validate_roles(bind)

    op.add_column(
        "upload_jobs",
        sa.Column("queue_lease_token", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "upload_jobs",
        sa.Column("queue_lease_expires_at", sa.Float(), nullable=True),
    )
    op.add_column(
        "upload_jobs",
        sa.Column(
            "queue_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "upload_jobs",
        sa.Column(
            "artwork_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_upload_jobs_queue_lease_pair",
        "upload_jobs",
        "(queue_lease_token IS NULL) = (queue_lease_expires_at IS NULL)",
    )
    op.create_check_constraint(
        "ck_upload_jobs_queue_attempts",
        "upload_jobs",
        "queue_attempts >= 0",
    )
    op.create_check_constraint(
        "ck_upload_jobs_artwork_attempts",
        "upload_jobs",
        "artwork_attempts >= 0",
    )
    op.create_index(
        "ix_upload_jobs_queue_recovery",
        "upload_jobs",
        ["status", "queue_lease_expires_at", "created_at", "id"],
    )

    op.execute(f"""
        GRANT SELECT(
            id,user_id,status,attempts,cover_data,processing_token,
            queue_lease_token,queue_lease_expires_at,queue_attempts,
            artwork_attempts,created_at,error
        ) ON public.upload_jobs TO {OWNER}
    """)
    op.execute(f"""
        GRANT UPDATE(
            status,attempts,error,processing_token,queue_lease_token,
            queue_lease_expires_at,queue_attempts,artwork_attempts
        ) ON public.upload_jobs TO {OWNER}
    """)
    op.execute(f"""
        CREATE POLICY upload_jobs_reconciliation ON public.upload_jobs
        FOR UPDATE TO {OWNER} USING (true) WITH CHECK (true);

        CREATE POLICY upload_jobs_reconciliation_select ON public.upload_jobs
        FOR SELECT TO {OWNER} USING (true);
    """)

    op.execute(f"GRANT CREATE ON SCHEMA {SCHEMA} TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.claim_upload_job(
            p_lease_seconds integer,p_max_attempts integer
        ) RETURNS TABLE(
            job_id text,user_id text,lease_token uuid,
            processing_token uuid,status text
        )
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 900
               OR p_max_attempts IS NULL OR p_max_attempts NOT BETWEEN 1 AND 10 THEN
                RAISE EXCEPTION 'Invalid upload lease configuration'
                    USING ERRCODE='22023';
            END IF;

            UPDATE public.upload_jobs AS job SET
                status=CASE WHEN job.status='completed'
                            THEN job.status ELSE 'failed' END,
                error=CASE WHEN job.status='completed'
                           THEN 'Artwork recovery attempts exhausted; source retained.'
                           ELSE 'Upload attempts exhausted after worker recovery; source retained.'
                      END,
                processing_token=CASE WHEN job.status='completed'
                                      THEN job.processing_token ELSE NULL END,
                queue_lease_token=NULL,
                queue_lease_expires_at=NULL
            WHERE (
                job.status IN ('pending','processing')
                AND job.attempts>=p_max_attempts
                AND (job.queue_lease_expires_at IS NULL
                     OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
            ) OR (
                job.status='completed' AND job.cover_data IS NOT NULL
                AND job.artwork_attempts>=p_max_attempts
                AND (job.queue_lease_expires_at IS NULL
                     OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
            );

            RETURN QUERY
            WITH candidate AS (
                SELECT job.id,job.user_id,job.status AS prior_status
                FROM public.upload_jobs AS job
                WHERE (
                    job.status IN ('pending','processing')
                    AND job.attempts<p_max_attempts
                    AND (job.queue_lease_expires_at IS NULL
                         OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
                ) OR (
                    job.status='completed' AND job.cover_data IS NOT NULL
                    AND job.artwork_attempts<p_max_attempts
                    AND (job.queue_lease_expires_at IS NULL
                         OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
                )
                ORDER BY job.created_at,job.id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            ),
            claimed AS (
                UPDATE public.upload_jobs AS job SET
                    status=CASE WHEN candidate.prior_status='completed'
                                THEN job.status ELSE 'processing' END,
                    attempts=CASE WHEN candidate.prior_status='completed'
                                  THEN job.attempts ELSE job.attempts+1 END,
                    processing_token=CASE WHEN candidate.prior_status='completed'
                                          THEN job.processing_token
                                          ELSE pg_catalog.gen_random_uuid() END,
                    queue_lease_token=pg_catalog.gen_random_uuid(),
                    queue_lease_expires_at=
                        EXTRACT(EPOCH FROM clock_timestamp())+p_lease_seconds,
                    queue_attempts=CASE
                        WHEN candidate.prior_status='completed'
                        THEN job.queue_attempts
                        ELSE job.queue_attempts+1
                    END,
                    artwork_attempts=CASE
                        WHEN candidate.prior_status='completed'
                        THEN job.artwork_attempts+1
                        ELSE job.artwork_attempts
                    END
                FROM candidate
                WHERE job.id=candidate.id
                RETURNING job.id::text AS id,job.user_id::text AS user_id,
                          job.queue_lease_token AS lease_token,
                          job.processing_token AS processing_token,
                          job.status::text AS status
            )
            SELECT claimed.id,claimed.user_id,claimed.lease_token,
                   claimed.processing_token,claimed.status
            FROM claimed;
        END
        $$;
    """)
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.renew_upload_job_lease(
            p_job_id text,p_user_id text,p_lease_token uuid,p_lease_seconds integer
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 900
               OR p_lease_token IS NULL THEN
                RAISE EXCEPTION 'Invalid upload lease renewal'
                    USING ERRCODE='22023';
            END IF;
            UPDATE public.upload_jobs AS job
            SET queue_lease_expires_at=
                EXTRACT(EPOCH FROM clock_timestamp())+p_lease_seconds
            WHERE job.id=p_job_id AND job.user_id=p_user_id
              AND job.queue_lease_token=p_lease_token
              AND job.queue_lease_expires_at>
                  EXTRACT(EPOCH FROM clock_timestamp())
              AND (
                  job.status='processing'
                  OR (job.status='completed' AND job.cover_data IS NOT NULL)
              );
            RETURN FOUND;
        END
        $$;
    """)
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.release_upload_job_lease(
            p_job_id text,p_user_id text,p_lease_token uuid
        ) RETURNS boolean
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF p_lease_token IS NULL THEN RETURN false; END IF;
            UPDATE public.upload_jobs AS job
            SET queue_lease_token=NULL,queue_lease_expires_at=NULL
            WHERE job.id=p_job_id AND job.user_id=p_user_id
              AND job.queue_lease_token=p_lease_token;
            RETURN FOUND;
        END
        $$;
    """)
    exposed = ", ".join(APP_ROLES)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC,{exposed}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {WORKER}")
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER}")

    verification = (
        bind.execute(
            sa.text("""
        SELECT
            pg_catalog.pg_get_userbyid(function.proowner) AS function_owner,
            function.prosecdef AS security_definer,
            function.proconfig,
            pg_catalog.has_function_privilege(
                :worker,function.oid,'EXECUTE'
            ) AS worker_execute,
            pg_catalog.has_function_privilege(
                'app_runtime',function.oid,'EXECUTE'
            ) AS runtime_execute,
            COALESCE(bool_or(acl.grantee=0
                AND acl.privilege_type='EXECUTE'),false) AS public_execute
        FROM unnest(CAST(:signatures AS regprocedure[])) AS requested(signature)
        JOIN pg_catalog.pg_proc AS function ON function.oid=requested.signature
        LEFT JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(
                function.proacl,
                pg_catalog.acldefault('f'::"char",function.proowner)
            )
        ) AS acl ON true
        GROUP BY function.oid
    """),
            {"worker": WORKER, "signatures": list(FUNCTIONS)},
        )
        .mappings()
        .all()
    )
    if len(verification) != len(FUNCTIONS) or any(
        row["function_owner"] != OWNER
        or not row["security_definer"]
        or tuple(row["proconfig"] or ()) != ("search_path=pg_catalog, pg_temp",)
        or not row["worker_execute"]
        or row["runtime_execute"]
        or row["public_execute"]
        for row in verification
    ):
        raise RuntimeError("0049 upload-queue function ACL verification failed")
    if bind.execute(
        sa.text(
            "SELECT pg_catalog.has_schema_privilege(:owner,:schema,'CREATE')"
        ),
        {"owner": OWNER, "schema": SCHEMA},
    ).scalar_one():
        raise RuntimeError("0049 upload-queue owner retained schema CREATE access")


def downgrade():
    raise RuntimeError(
        "0049 is forward-only; upload queue lease history must not be discarded"
    )
