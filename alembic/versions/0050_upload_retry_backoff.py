"""Persist bounded upload retry schedules in PostgreSQL."""

import sqlalchemy as sa

from alembic import op

revision = "0050_upload_retry_backoff"
down_revision = "0049_upload_queue_reconciliation"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
WORKER = "storage_cleanup_worker"
SIGNATURE = "vervfy_storage.claim_upload_job(integer,integer)"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0050 requires the public application schema")
    if bind.execute(
        sa.text("""
        SELECT count(*)=2 AND bool_and(
            CASE rolname
                WHEN :owner THEN NOT rolcanlogin AND NOT rolinherit
                     AND NOT rolsuper AND NOT rolbypassrls
                     AND NOT rolcreatedb AND NOT rolcreaterole
                     AND NOT rolreplication
                WHEN :worker THEN rolcanlogin AND NOT rolinherit
                     AND NOT rolsuper AND NOT rolbypassrls
                     AND NOT rolcreatedb AND NOT rolcreaterole
                     AND NOT rolreplication
            END
        )
        FROM pg_catalog.pg_roles WHERE rolname IN (:owner,:worker)
    """),
        {"owner": OWNER, "worker": WORKER},
    ).scalar_one() is not True:
        raise RuntimeError("0050 requires the restricted storage roles")
    if bind.execute(
        sa.text("SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')"),
        {"owner": OWNER},
    ).scalar_one() is not True:
        raise RuntimeError(f"Migration login must be able to SET ROLE {OWNER}")

    op.add_column(
        "upload_jobs",
        sa.Column("retry_not_before", sa.Float(), nullable=True),
    )
    op.create_check_constraint(
        "ck_upload_jobs_retry_not_before",
        "upload_jobs",
        "retry_not_before IS NULL OR retry_not_before >= 0",
    )
    op.drop_index("ix_upload_jobs_queue_recovery", table_name="upload_jobs")
    op.create_index(
        "ix_upload_jobs_queue_recovery",
        "upload_jobs",
        ["status", "retry_not_before", "queue_lease_expires_at", "created_at", "id"],
    )
    op.execute(
        f"GRANT SELECT(retry_not_before),UPDATE(retry_not_before) "
        f"ON public.upload_jobs TO {OWNER}"
    )

    op.execute(f"GRANT CREATE ON SCHEMA vervfy_storage TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute("""
        CREATE OR REPLACE FUNCTION vervfy_storage.claim_upload_job(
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
                queue_lease_expires_at=NULL,
                retry_not_before=NULL
            WHERE (
                job.status IN ('pending','processing')
                AND job.attempts>=p_max_attempts
                AND (job.queue_lease_expires_at IS NULL
                     OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
                AND (job.retry_not_before IS NULL
                     OR job.retry_not_before<=EXTRACT(EPOCH FROM clock_timestamp()))
            ) OR (
                job.status='completed' AND job.cover_data IS NOT NULL
                AND job.artwork_attempts>=p_max_attempts
                AND (job.queue_lease_expires_at IS NULL
                     OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
                AND (job.retry_not_before IS NULL
                     OR job.retry_not_before<=EXTRACT(EPOCH FROM clock_timestamp()))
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
                    AND (job.retry_not_before IS NULL
                         OR job.retry_not_before<=EXTRACT(EPOCH FROM clock_timestamp()))
                ) OR (
                    job.status='completed' AND job.cover_data IS NOT NULL
                    AND job.artwork_attempts<p_max_attempts
                    AND (job.queue_lease_expires_at IS NULL
                         OR job.queue_lease_expires_at<=EXTRACT(EPOCH FROM clock_timestamp()))
                    AND (job.retry_not_before IS NULL
                         OR job.retry_not_before<=EXTRACT(EPOCH FROM clock_timestamp()))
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
                    END,
                    retry_not_before=NULL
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
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_storage FROM {OWNER}")

    verification = bind.execute(
        sa.text("""
        SELECT pg_catalog.pg_get_userbyid(function.proowner) AS function_owner,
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
        FROM pg_catalog.pg_proc AS function
        LEFT JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(
                function.proacl,
                pg_catalog.acldefault('f'::"char",function.proowner)
            )
        ) AS acl ON true
        WHERE function.oid=CAST(:signature AS regprocedure)
        GROUP BY function.oid
    """),
        {"worker": WORKER, "signature": SIGNATURE},
    ).mappings().one()
    if (
        verification["function_owner"] != OWNER
        or not verification["security_definer"]
        or tuple(verification["proconfig"] or ())
        != ("search_path=pg_catalog, pg_temp",)
        or not verification["worker_execute"]
        or verification["runtime_execute"]
        or verification["public_execute"]
        or bind.execute(
            sa.text(
                "SELECT pg_catalog.has_schema_privilege(:owner,'vervfy_storage','CREATE')"
            ),
            {"owner": OWNER},
        ).scalar_one()
    ):
        raise RuntimeError("0050 upload retry function ACL verification failed")


def downgrade():
    raise RuntimeError(
        "0050 is forward-only; durable retry schedules must not be discarded"
    )
