"""Add reviewer-approved, bounded recovery for terminal cleanup items.

The direct migrator needs temporary CREATE and SET ROLE access to the
existing storage table/schema owners; revoke those DBA grants after upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0066_terminal_cleanup_recovery"
down_revision = "0065_protect_maintainer_storage_queue"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
STORAGE_OWNER = "vervfy_storage_lifecycle_owner"
STORAGE_EXECUTOR = "vervfy_storage_cleanup"
B2_OWNER = "vervfy_b2_deletion_owner"
B2_WORKER = "b2_deletion_worker"
APP_RUNTIME = "app_runtime"
STORAGE_WORKER = "storage_cleanup_worker"
PROTECTED_OWNER = "b9bebd0b06e541d6889224e6e9fb88a6"
OWNER_A = "9db0e131461940ec9d3fc22654e13346"
MAX_RECOVERY_ATTEMPTS = 3


def _read_physical_gates(bind):
    bind.exec_driver_sql(f"SET LOCAL ROLE {STORAGE_OWNER}")
    storage_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton
    """)).scalar_one()
    bind.exec_driver_sql("RESET ROLE")
    bind.exec_driver_sql(f"SET LOCAL ROLE {B2_OWNER}")
    b2_gate = bind.execute(sa.text("""
        SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton
    """)).scalar_one()
    bind.exec_driver_sql("RESET ROLE")
    return storage_gate, b2_gate


def _require_function_identity(bind, schema, name, signature, owner, executor):
    row = bind.execute(sa.text(f"""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,
               pg_catalog.has_function_privilege(:executor,p.oid,'EXECUTE'),
               pg_catalog.has_function_privilege(:runtime,p.oid,'EXECUTE'),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                   ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
               )
          FROM pg_catalog.pg_proc p
          JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
         WHERE n.nspname='{schema}' AND p.proname='{name}'
           AND pg_catalog.oidvectortypes(p.proargtypes)='{signature}'
    """), {"executor": executor, "runtime": APP_RUNTIME}).one_or_none()
    if row is None or tuple(row) != (
        owner, True, ["search_path=pg_catalog, pg_temp"],
        True, False, False,
    ):
        raise RuntimeError(
            f"0066 {schema}.{name} security postflight failed: "
            f"{None if row is None else tuple(row)!r}"
        )


def _require_reviewer_function(bind, schema, name, signature, worker):
    row = bind.execute(sa.text(f"""
        SELECT pg_catalog.has_schema_privilege(
                   :reviewer,'{schema}','USAGE'
               ),
               pg_catalog.has_function_privilege(
                   :reviewer,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   :worker,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   'app_runtime',p.oid,'EXECUTE'
               ),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                   ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
               )
          FROM pg_catalog.pg_proc p
          JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
         WHERE n.nspname='{schema}' AND p.proname='{name}'
           AND pg_catalog.oidvectortypes(p.proargtypes)='{signature}'
    """), {
        "reviewer": MIGRATOR,
        "worker": worker,
    }).one_or_none()
    if row is None or tuple(row) != (True, True, False, False, False):
        raise RuntimeError(
            f"0066 {schema}.{name} reviewer ACL postflight failed: "
            f"{None if row is None else tuple(row)!r}"
        )


def _table_owner_for_ddl(bind, relation):
    owner = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(c.relowner)
          FROM pg_catalog.pg_class c
          JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname=:schema AND c.relname=:table
    """), {
        "schema": relation.split(".", 1)[0],
        "table": relation.split(".", 1)[1],
    }).scalar_one_or_none()
    if owner is None:
        raise RuntimeError(f"0066 required table {relation} is missing")
    if not bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')
    """), {"owner": owner}).scalar_one():
        raise RuntimeError(
            f"0066 requires temporary SET ROLE membership for table owner {owner}"
        )
    return bind.dialect.identifier_preparer.quote(owner)


def _schema_owner_for_ddl(bind, schema):
    owner = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(n.nspowner)
          FROM pg_catalog.pg_namespace n
         WHERE n.nspname=:schema
    """), {"schema": schema}).scalar_one_or_none()
    if owner is None:
        raise RuntimeError(f"0066 required schema {schema} is missing")
    if not bind.execute(sa.text("""
        SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')
    """), {"owner": owner}).scalar_one():
        raise RuntimeError(
            f"0066 requires temporary SET ROLE membership for schema owner {owner}"
        )
    return bind.dialect.identifier_preparer.quote(owner)


def _require_b2_identity_helper(bind):
    row = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,
               pg_catalog.has_schema_privilege(
                   :b2_owner,'vervfy_storage','USAGE'
               ),
               pg_catalog.has_function_privilege(
                   :b2_owner,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   :storage_worker,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   :storage_executor,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   :worker,p.oid,'EXECUTE'
               ),
               pg_catalog.has_function_privilege(
                   'app_runtime',p.oid,'EXECUTE'
               ),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))
                   ) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
               )
          FROM pg_catalog.pg_proc p
          JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
         WHERE n.nspname='vervfy_storage'
           AND p.proname='_b2_recovery_identity_matches'
           AND pg_catalog.oidvectortypes(p.proargtypes)=
               'uuid, text, text, bigint, text, text'
    """), {
        "b2_owner": B2_OWNER,
        "storage_worker": STORAGE_WORKER,
        "storage_executor": STORAGE_EXECUTOR,
        "worker": B2_WORKER,
    }).one_or_none()
    expected = (
        STORAGE_OWNER, True, ["search_path=pg_catalog, pg_temp"],
        True, True, False, False, False, False, False,
    )
    if row is None or tuple(row) != expected:
        raise RuntimeError(
            "0066 B2 recovery identity helper security postflight failed: "
            f"{None if row is None else tuple(row)!r}"
        )


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0066 requires PostgreSQL")
    identity = bind.execute(
        sa.text("SELECT session_user,current_user,current_database()")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0066 must run through the direct vervfy_prod_migrator login"
        )
    revisions = bind.execute(
        sa.text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revisions != ["0065_protect_maintainer_storage_queue"]:
        raise RuntimeError("0066 requires the exact 0065 Alembic revision")

    for role in (STORAGE_OWNER, B2_OWNER):
        if not bind.execute(
            sa.text("SELECT pg_catalog.pg_has_role(current_user,:role,'SET')"),
            {"role": role},
        ).scalar_one():
            raise RuntimeError(f"0066 migration login cannot SET ROLE to {role}")
        restricted = bind.execute(sa.text("""
            SELECT NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
               AND NOT rolcreatedb AND NOT rolcreaterole
            FROM pg_catalog.pg_roles WHERE rolname=:role
        """), {"role": role}).scalar_one_or_none()
        if restricted is not True:
            raise RuntimeError(f"0066 requires restricted role {role}")

    for role, schema in (
        (STORAGE_OWNER, "vervfy_storage"),
        (B2_OWNER, "vervfy_b2"),
    ):
        if not bind.execute(sa.text("""
            SELECT pg_catalog.has_schema_privilege(:owner,:schema,'CREATE')
        """), {"owner": role, "schema": schema}).scalar_one():
            raise RuntimeError(
                f"0066 requires the DBA-provisioned temporary CREATE privilege "
                f"for {role}"
            )
    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0066 requires both physical deletion gates to remain closed")

    storage_jobs_owner = _table_owner_for_ddl(
        bind, "vervfy_storage.cleanup_jobs"
    )
    b2_items_owner = _table_owner_for_ddl(
        bind, "vervfy_b2.account_deletion_items"
    )
    storage_schema_owner = _schema_owner_for_ddl(bind, "vervfy_storage")
    b2_schema_owner = _schema_owner_for_ddl(bind, "vervfy_b2")

    op.execute(f"SET LOCAL ROLE {storage_jobs_owner}")
    op.execute(f"""
        ALTER TABLE vervfy_storage.cleanup_jobs
            ADD COLUMN recovery_attempts smallint NOT NULL DEFAULT 0
                CHECK(recovery_attempts BETWEEN 0 AND {MAX_RECOVERY_ATTEMPTS}),
            ADD COLUMN recovery_approval_id uuid
    """)
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    op.execute("""
        CREATE TABLE vervfy_storage.cleanup_recovery_approvals(
            id uuid PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
            object_id uuid NOT NULL,
            tenant_id text NOT NULL,
            object_path text NOT NULL,
            object_kind text NOT NULL,
            approved_by text NOT NULL,
            approval_reference text NOT NULL
                CHECK(length(btrim(approval_reference)) BETWEEN 1 AND 200
                      AND approval_reference !~ '[[:cntrl:]]'),
            reason text NOT NULL
                CHECK(length(btrim(reason)) BETWEEN 10 AND 1000),
            attempt_limit smallint NOT NULL
                CHECK(attempt_limit BETWEEN 1 AND 3),
            attempts_used smallint NOT NULL DEFAULT 0
                CHECK(attempts_used BETWEEN 0 AND 3),
            CHECK(attempts_used<=attempt_limit),
            status text NOT NULL DEFAULT 'approved'
                CHECK(status IN ('approved','completed','exhausted','stopped')),
            created_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            finished_at timestamptz
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX cleanup_recovery_one_active_per_item
            ON vervfy_storage.cleanup_recovery_approvals(object_id)
            WHERE status='approved'
    """)
    op.execute("""
        CREATE TABLE vervfy_storage.cleanup_recovery_events(
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            approval_id uuid NOT NULL
                REFERENCES vervfy_storage.cleanup_recovery_approvals(id),
            event_type text NOT NULL CHECK(event_type IN (
                'approved','attempt_claimed','retry_scheduled','held',
                'completed','exhausted','stopped'
            )),
            actor text NOT NULL,
            attempt_number smallint,
            failure_code text,
            occurred_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp()
        )
    """)
    op.execute("""
        CREATE FUNCTION vervfy_storage._b2_recovery_identity_matches(
            p_object_id uuid,p_owner text,p_version text,p_size bigint,
            p_digest text,p_content_type text
        ) RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT EXISTS(
                SELECT 1 FROM vervfy_b2.objects AS o
                 WHERE o.id=p_object_id AND o.owner=p_owner
                   AND o.state='ready' AND o.version=p_version
                   AND o.size=p_size AND o.digest=p_digest
                   AND o.content_type=p_content_type
            )
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
          vervfy_storage._b2_recovery_identity_matches(
            uuid,text,text,bigint,text,text
          ) FROM PUBLIC
    """)
    op.execute(f"""
        GRANT EXECUTE ON FUNCTION
          vervfy_storage._b2_recovery_identity_matches(
            uuid,text,text,bigint,text,text
          ) TO {B2_OWNER}
    """)
    op.execute(f"""
        REVOKE EXECUTE ON FUNCTION
          vervfy_storage._b2_recovery_identity_matches(
            uuid,text,text,bigint,text,text
          ) FROM {APP_RUNTIME},{STORAGE_WORKER},{STORAGE_EXECUTOR},{B2_WORKER}
    """)
    for table in (
        "cleanup_recovery_approvals",
        "cleanup_recovery_events",
    ):
        op.execute(
            f"ALTER TABLE vervfy_storage.{table} ENABLE ROW LEVEL SECURITY"
        )
        op.execute(
            f"ALTER TABLE vervfy_storage.{table} FORCE ROW LEVEL SECURITY"
        )
        op.execute(
            f"CREATE POLICY cleanup_recovery_owner ON vervfy_storage.{table} "
            f"TO {STORAGE_OWNER} USING(true) WITH CHECK(true)"
        )
        op.execute(f"REVOKE ALL ON vervfy_storage.{table} FROM PUBLIC")
        op.execute(
            f"REVOKE ALL ON vervfy_storage.{table} FROM "
            f"{APP_RUNTIME},{STORAGE_WORKER},{STORAGE_EXECUTOR},{B2_WORKER}"
        )
    op.execute("""
        CREATE POLICY cleanup_recovery_reviewer_read
        ON vervfy_storage.cleanup_recovery_approvals
        FOR SELECT TO vervfy_prod_migrator USING(true)
    """)
    op.execute("""
        CREATE POLICY cleanup_recovery_events_reviewer_read
        ON vervfy_storage.cleanup_recovery_events
        FOR SELECT TO vervfy_prod_migrator USING(true)
    """)
    op.execute(f"""
        GRANT SELECT,INSERT,UPDATE ON
          vervfy_storage.cleanup_recovery_approvals TO {STORAGE_OWNER}
    """)
    op.execute(f"""
        GRANT SELECT,INSERT ON
          vervfy_storage.cleanup_recovery_events TO {STORAGE_OWNER}
    """)
    op.execute(f"""
        GRANT SELECT ON
          vervfy_storage.cleanup_recovery_approvals,
          vervfy_storage.cleanup_recovery_events TO {MIGRATOR}
    """)
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {storage_schema_owner}")
    op.execute(
        f"GRANT USAGE ON SCHEMA vervfy_storage TO {MIGRATOR},{B2_OWNER}"
    )
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")

    op.execute(f"""
        CREATE FUNCTION vervfy_storage.approve_cleanup_recovery(
            p_object uuid,p_approval_reference text,p_reason text
        ) RETURNS uuid
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE
            obj vervfy_storage.objects%ROWTYPE;
            job vervfy_storage.cleanup_jobs%ROWTYPE;
            approval_id uuid;
            original_failure text;
            remaining smallint;
        BEGIN
            IF session_user<>'{MIGRATOR}'
               OR p_object IS NULL
               OR p_approval_reference IS NULL
               OR length(btrim(p_approval_reference)) NOT BETWEEN 1 AND 200
               OR p_approval_reference ~ '[[:cntrl:]]'
               OR p_reason IS NULL
               OR length(btrim(p_reason)) NOT BETWEEN 10 AND 1000 THEN
                RAISE EXCEPTION 'Cleanup recovery requires a reviewer approval'
                    USING ERRCODE='42501';
            END IF;

            SELECT * INTO obj FROM vervfy_storage.objects
             WHERE id=p_object FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Cleanup recovery object does not exist'
                    USING ERRCODE='55000';
            END IF;
            SELECT * INTO job FROM vervfy_storage.cleanup_jobs
             WHERE object_id=p_object FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Cleanup recovery obligation does not exist'
                    USING ERRCODE='55000';
            END IF;

            IF job.state NOT IN ('held','manual_review')
               OR job.claim_token IS NOT NULL OR job.lease_until IS NOT NULL
               OR job.recovery_approval_id IS NOT NULL
               OR job.recovery_attempts>={MAX_RECOVERY_ATTEMPTS}
               OR obj.tenant_id IN ('{PROTECTED_OWNER}','{OWNER_A}')
               OR obj.classification IS DISTINCT FROM 'managed'
               OR obj.tenant_id IS NULL
               OR job.requested_by IS DISTINCT FROM obj.tenant_id
               OR NOT obj.upload_verified
               OR obj.kind='legacy'
               OR obj.state NOT IN ('ready','live','retired','deleting')
               OR vervfy_storage._has_references(obj.path) THEN
                RAISE EXCEPTION 'Cleanup recovery item is not safely eligible'
                    USING ERRCODE='55000';
            END IF;

            original_failure:=job.error_code;
            remaining:={MAX_RECOVERY_ATTEMPTS}-job.recovery_attempts;
            INSERT INTO vervfy_storage.cleanup_recovery_approvals(
                object_id,tenant_id,object_path,object_kind,approved_by,
                approval_reference,reason,attempt_limit
            ) VALUES (
                p_object,obj.tenant_id,obj.path,obj.kind,session_user,
                btrim(p_approval_reference),btrim(p_reason),remaining
            ) RETURNING id INTO approval_id;

            UPDATE vervfy_storage.cleanup_jobs
               SET state='pending',available_at=pg_catalog.clock_timestamp(),
                   claim_token=NULL,lease_until=NULL,error_code=NULL,
                   exhaustion_reason=NULL,recovery_approval_id=approval_id
             WHERE object_id=p_object;
            INSERT INTO vervfy_storage.cleanup_recovery_events(
                approval_id,event_type,actor,attempt_number,failure_code
            ) VALUES(
                approval_id,'approved',session_user,job.recovery_attempts,
                original_failure
            );
            RETURN approval_id;
        END
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION
          vervfy_storage.approve_cleanup_recovery(uuid,text,text) FROM PUBLIC
    """)
    op.execute(f"""
        GRANT EXECUTE ON FUNCTION
          vervfy_storage.approve_cleanup_recovery(uuid,text,text) TO {MIGRATOR}
    """)
    op.execute(f"""
        REVOKE EXECUTE ON FUNCTION
          vervfy_storage.approve_cleanup_recovery(uuid,text,text)
          FROM {APP_RUNTIME},{STORAGE_WORKER},{STORAGE_EXECUTOR},{B2_WORKER}
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_storage.claim_next_cleanup()
        RETURNS TABLE(object_id uuid,object_path text,claim_token uuid)
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE candidate uuid; obj vervfy_storage.objects%ROWTYPE;
                job vervfy_storage.cleanup_jobs%ROWTYPE;
                approval vervfy_storage.cleanup_recovery_approvals%ROWTYPE;
                v_object_id uuid; v_path text; v_token uuid;
        BEGIN
        IF session_user<>'{STORAGE_WORKER}' THEN
            RAISE EXCEPTION 'Cleanup claims require the dedicated worker role'
                USING ERRCODE='42501';
        END IF;
        IF NOT vervfy_storage.cleanup_gate_is_open() THEN RETURN; END IF;

            FOR candidate IN
                SELECT j.object_id FROM vervfy_storage.cleanup_jobs AS j
                WHERE (j.state='pending' AND j.available_at<=pg_catalog.clock_timestamp())
                   OR (j.state='claimed' AND j.lease_until<=pg_catalog.clock_timestamp())
                ORDER BY j.available_at,j.object_id
                LIMIT 64
            LOOP
                SELECT * INTO obj FROM vervfy_storage.objects
                    WHERE id=candidate FOR UPDATE SKIP LOCKED;
                IF NOT FOUND THEN CONTINUE; END IF;
                SELECT * INTO job FROM vervfy_storage.cleanup_jobs AS cleanup_jobs
                    WHERE cleanup_jobs.object_id=candidate FOR UPDATE SKIP LOCKED;
                IF NOT FOUND OR NOT (
                    (job.state='pending' AND job.available_at<=pg_catalog.clock_timestamp())
                    OR (job.state='claimed' AND job.lease_until<=pg_catalog.clock_timestamp())
                ) THEN CONTINUE; END IF;

                IF job.recovery_approval_id IS NOT NULL THEN
                    SELECT * INTO approval
                      FROM vervfy_storage.cleanup_recovery_approvals
                     WHERE id=job.recovery_approval_id
                       AND object_id=candidate
                       AND status='approved'
                       AND tenant_id=obj.tenant_id
                       AND object_path=obj.path
                       AND object_kind=obj.kind
                     FOR UPDATE;
                    IF NOT FOUND OR job.recovery_attempts>={MAX_RECOVERY_ATTEMPTS}
                       OR approval.attempts_used>=approval.attempt_limit THEN
                        UPDATE vervfy_storage.cleanup_jobs
                           SET state='manual_review',claim_token=NULL,
                               lease_until=NULL,recovery_approval_id=NULL
                         WHERE object_id=candidate;
                        UPDATE vervfy_storage.cleanup_recovery_approvals
                           SET status='exhausted',
                               finished_at=pg_catalog.clock_timestamp()
                         WHERE id=job.recovery_approval_id AND status='approved';
                        INSERT INTO vervfy_storage.cleanup_recovery_events(
                            approval_id,event_type,actor,attempt_number,
                            failure_code
                        )
                        SELECT id,'exhausted',session_user,attempts_used,
                               'attempt_limit_reached'
                          FROM vervfy_storage.cleanup_recovery_approvals
                         WHERE id=job.recovery_approval_id;
                        CONTINUE;
                    END IF;
                ELSIF job.attempts>=8 THEN
                    UPDATE vervfy_storage.cleanup_jobs
                       SET state='manual_review',claim_token=NULL,
                           lease_until=NULL,
                           exhaustion_reason=CASE WHEN job.state='claimed'
                               THEN 'attempt_limit_lease_expired'
                               ELSE 'attempt_limit_reached' END
                     WHERE object_id=candidate;
                    CONTINUE;
                END IF;

                IF obj.classification<>'managed' OR NOT obj.upload_verified
                   OR obj.kind='legacy'
                   OR obj.state NOT IN ('ready','live','retired','deleting') THEN
                    UPDATE vervfy_storage.cleanup_jobs
                       SET state='held',claim_token=NULL,lease_until=NULL,
                           error_code='unsafe_object_state',
                           recovery_approval_id=NULL
                     WHERE object_id=candidate;
                    IF job.recovery_approval_id IS NOT NULL THEN
                        UPDATE vervfy_storage.cleanup_recovery_approvals
                           SET status='stopped',
                               finished_at=pg_catalog.clock_timestamp()
                         WHERE id=job.recovery_approval_id AND status='approved';
                        INSERT INTO vervfy_storage.cleanup_recovery_events(
                            approval_id,event_type,actor,attempt_number,
                            failure_code
                        )
                        SELECT id,'stopped',session_user,
                               job.recovery_attempts,'unsafe_object_state'
                          FROM vervfy_storage.cleanup_recovery_approvals
                         WHERE id=job.recovery_approval_id;
                    END IF;
                    CONTINUE;
                END IF;
                IF vervfy_storage._has_references(obj.path) THEN
                    UPDATE vervfy_storage.cleanup_jobs
                       SET state='pending',
                           available_at=pg_catalog.clock_timestamp()+interval '60 seconds',
                           claim_token=NULL,lease_until=NULL,error_code='referenced'
                     WHERE object_id=candidate;
                    CONTINUE;
                END IF;

                v_token:=pg_catalog.gen_random_uuid();
                UPDATE vervfy_storage.objects SET state='deleting'
                    WHERE id=candidate;
                UPDATE vervfy_storage.cleanup_jobs
                   SET state='claimed',
                       attempts=CASE WHEN job.recovery_approval_id IS NULL
                                     THEN attempts+1 ELSE attempts END,
                       recovery_attempts=CASE
                           WHEN job.recovery_approval_id IS NOT NULL
                           THEN recovery_attempts+1 ELSE recovery_attempts END,
                       claim_token=v_token,
                       lease_until=pg_catalog.clock_timestamp()+interval '60 seconds',
                       error_code=CASE WHEN job.state='claimed'
                                       THEN 'lease_expired' ELSE NULL END
                 WHERE object_id=candidate;
                IF job.recovery_approval_id IS NOT NULL THEN
                    UPDATE vervfy_storage.cleanup_recovery_approvals
                       SET attempts_used=attempts_used+1
                     WHERE id=job.recovery_approval_id;
                    INSERT INTO vervfy_storage.cleanup_recovery_events(
                        approval_id,event_type,actor,attempt_number
                    ) VALUES(
                        job.recovery_approval_id,'attempt_claimed',session_user,
                        job.recovery_attempts+1
                    );
                END IF;
                v_object_id:=candidate;
                v_path:=obj.path;
                RETURN QUERY SELECT v_object_id,v_path,v_token;
                RETURN;
            END LOOP;
        END $$
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_storage.complete_cleanup(
            p_object uuid,p_token uuid
        ) RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE obj vervfy_storage.objects%ROWTYPE;
                job vervfy_storage.cleanup_jobs%ROWTYPE;
        BEGIN
            SELECT * INTO obj FROM vervfy_storage.objects
             WHERE id=p_object FOR UPDATE;
            IF NOT FOUND THEN RETURN false; END IF;
            SELECT * INTO job FROM vervfy_storage.cleanup_jobs
             WHERE object_id=p_object FOR UPDATE;
            IF NOT FOUND OR job.state<>'claimed'
               OR job.claim_token IS DISTINCT FROM p_token
               OR job.lease_until<=pg_catalog.clock_timestamp()
               OR obj.state<>'deleting' THEN
                RETURN false;
            END IF;
            IF job.recovery_approval_id IS NOT NULL AND NOT EXISTS(
                SELECT 1 FROM vervfy_storage.cleanup_recovery_approvals
                 WHERE id=job.recovery_approval_id AND object_id=p_object
                   AND status='approved'
            ) THEN
                RETURN false;
            END IF;
            UPDATE vervfy_storage.objects SET state='deleted' WHERE id=p_object;
            UPDATE vervfy_storage.cleanup_jobs
               SET state='done',claim_token=NULL,lease_until=NULL,error_code=NULL
             WHERE object_id=p_object;
            IF job.recovery_approval_id IS NOT NULL THEN
                UPDATE vervfy_storage.cleanup_recovery_approvals
                   SET status='completed',finished_at=pg_catalog.clock_timestamp()
                 WHERE id=job.recovery_approval_id AND status='approved';
                INSERT INTO vervfy_storage.cleanup_recovery_events(
                    approval_id,event_type,actor,attempt_number
                ) VALUES(
                    job.recovery_approval_id,'completed',session_user,
                    job.recovery_attempts
                );
            END IF;
            RETURN true;
        END $$
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_storage.retry_cleanup(
            p_object uuid,p_token uuid,p_error_code text
        ) RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE obj vervfy_storage.objects%ROWTYPE;
                job vervfy_storage.cleanup_jobs%ROWTYPE;
                approval vervfy_storage.cleanup_recovery_approvals%ROWTYPE;
                delay_seconds integer;
                recovery_state text;
        BEGIN
            IF p_error_code IS NULL OR p_error_code NOT IN (
                'storage_unavailable','storage_timeout','storage_ambiguous',
                'storage_rejected','storage_unknown'
            ) THEN
                RAISE EXCEPTION 'Invalid cleanup failure code';
            END IF;
            SELECT * INTO obj FROM vervfy_storage.objects
             WHERE id=p_object FOR UPDATE;
            IF NOT FOUND THEN RETURN false; END IF;
            SELECT * INTO job FROM vervfy_storage.cleanup_jobs
             WHERE object_id=p_object FOR UPDATE;
            IF NOT FOUND OR job.state<>'claimed'
               OR job.claim_token IS DISTINCT FROM p_token
               OR job.lease_until<=pg_catalog.clock_timestamp()
               OR obj.state<>'deleting' THEN
                RETURN false;
            END IF;
            delay_seconds:=LEAST(
                3600,5*pg_catalog.power(2,LEAST(job.attempts-1,10))::integer
            );
            recovery_state:='pending';
            IF job.recovery_approval_id IS NOT NULL THEN
                SELECT * INTO approval
                  FROM vervfy_storage.cleanup_recovery_approvals
                 WHERE id=job.recovery_approval_id AND status='approved'
                 FOR UPDATE;
                IF NOT FOUND OR job.recovery_attempts>=
                    {MAX_RECOVERY_ATTEMPTS}
                   OR approval.attempts_used>=approval.attempt_limit THEN
                    recovery_state:='manual_review';
                    UPDATE vervfy_storage.cleanup_recovery_approvals
                       SET status='exhausted',
                           finished_at=pg_catalog.clock_timestamp()
                     WHERE id=job.recovery_approval_id AND status='approved';
                    INSERT INTO vervfy_storage.cleanup_recovery_events(
                        approval_id,event_type,actor,attempt_number,failure_code
                    )
                    SELECT id,'exhausted',session_user,attempts_used,p_error_code
                      FROM vervfy_storage.cleanup_recovery_approvals
                     WHERE id=job.recovery_approval_id;
                ELSE
                    INSERT INTO vervfy_storage.cleanup_recovery_events(
                        approval_id,event_type,actor,attempt_number,failure_code
                    ) VALUES(
                        job.recovery_approval_id,'retry_scheduled',session_user,
                        job.recovery_attempts,p_error_code
                    );
                END IF;
            ELSE
                recovery_state:=CASE WHEN job.attempts>=8
                                     THEN 'manual_review' ELSE 'pending' END;
            END IF;
            UPDATE vervfy_storage.cleanup_jobs
               SET state=recovery_state,
                   exhaustion_reason=CASE
                       WHEN recovery_state='manual_review'
                            AND job.recovery_approval_id IS NULL
                       THEN 'attempt_limit_provider_failure'
                       ELSE NULL END,
                   available_at=pg_catalog.clock_timestamp()
                       +pg_catalog.make_interval(secs=>delay_seconds),
                   claim_token=NULL,lease_until=NULL,error_code=p_error_code,
                   recovery_approval_id=CASE
                       WHEN recovery_state='manual_review' THEN NULL
                       ELSE recovery_approval_id END
             WHERE object_id=p_object;
            RETURN true;
        END $$
    """)
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {b2_items_owner}")
    op.execute(f"""
        ALTER TABLE vervfy_b2.account_deletion_items
            ADD COLUMN recovery_attempts smallint NOT NULL DEFAULT 0
                CHECK(recovery_attempts BETWEEN 0 AND {MAX_RECOVERY_ATTEMPTS}),
            ADD COLUMN recovery_approval_id uuid
    """)
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {B2_OWNER}")
    op.execute("""
        CREATE TABLE vervfy_b2.account_deletion_recovery_approvals(
            id uuid PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
            request_id uuid NOT NULL,
            object_id uuid NOT NULL,
            owner text NOT NULL,
            object_key text NOT NULL,
            provider_version_id text NOT NULL,
            size bigint NOT NULL,
            digest text NOT NULL,
            content_type text NOT NULL,
            approved_by text NOT NULL,
            approval_reference text NOT NULL
                CHECK(length(btrim(approval_reference)) BETWEEN 1 AND 200
                      AND approval_reference !~ '[[:cntrl:]]'),
            reason text NOT NULL
                CHECK(length(btrim(reason)) BETWEEN 10 AND 1000),
            attempt_limit smallint NOT NULL
                CHECK(attempt_limit BETWEEN 1 AND 3),
            attempts_used smallint NOT NULL DEFAULT 0
                CHECK(attempts_used BETWEEN 0 AND 3),
            CHECK(attempts_used<=attempt_limit),
            status text NOT NULL DEFAULT 'approved'
                CHECK(status IN ('approved','completed','exhausted','stopped')),
            created_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            finished_at timestamptz,
            FOREIGN KEY(request_id,object_id)
                REFERENCES vervfy_b2.account_deletion_items(request_id,object_id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX b2_recovery_one_active_per_item
            ON vervfy_b2.account_deletion_recovery_approvals(request_id,object_id)
            WHERE status='approved'
    """)
    op.execute("""
        CREATE TABLE vervfy_b2.account_deletion_recovery_events(
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            approval_id uuid NOT NULL
                REFERENCES vervfy_b2.account_deletion_recovery_approvals(id),
            event_type text NOT NULL CHECK(event_type IN (
                'approved','attempt_claimed','retry_scheduled','held',
                'completed','exhausted','stopped'
            )),
            actor text NOT NULL,
            attempt_number smallint,
            failure_code text,
            occurred_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp()
        )
    """)
    for table in (
        "account_deletion_recovery_approvals",
        "account_deletion_recovery_events",
    ):
        op.execute(f"ALTER TABLE vervfy_b2.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE vervfy_b2.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY b2_recovery_owner ON vervfy_b2.{table} "
            f"TO {B2_OWNER} USING(true) WITH CHECK(true)"
        )
        op.execute(f"REVOKE ALL ON vervfy_b2.{table} FROM PUBLIC")
        op.execute(
            f"REVOKE ALL ON vervfy_b2.{table} FROM "
            f"{APP_RUNTIME},{B2_WORKER},{MIGRATOR}"
        )
    op.execute("""
        CREATE POLICY b2_recovery_reviewer_read
        ON vervfy_b2.account_deletion_recovery_approvals
        FOR SELECT TO vervfy_prod_migrator USING(true)
    """)
    op.execute("""
        CREATE POLICY b2_recovery_events_reviewer_read
        ON vervfy_b2.account_deletion_recovery_events
        FOR SELECT TO vervfy_prod_migrator USING(true)
    """)
    op.execute(f"""
        GRANT SELECT,INSERT,UPDATE ON
          vervfy_b2.account_deletion_recovery_approvals TO {B2_OWNER}
    """)
    op.execute(f"""
        GRANT SELECT,INSERT ON
          vervfy_b2.account_deletion_recovery_events TO {B2_OWNER}
    """)
    op.execute(f"""
        GRANT SELECT ON
          vervfy_b2.account_deletion_recovery_approvals,
          vervfy_b2.account_deletion_recovery_events TO {MIGRATOR}
    """)
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {b2_schema_owner}")
    op.execute(f"GRANT USAGE ON SCHEMA vervfy_b2 TO {MIGRATOR}")
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {B2_OWNER}")

    # Remove the earlier replay function; all replays now require a per-item
    # approval row and consume the global three-attempt recovery budget.
    op.execute("""
        DROP FUNCTION vervfy_b2.requeue_account_deletion_item(uuid,uuid)
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.claim_account_deletion_items(
            p_limit integer,p_lease_seconds integer
        ) RETURNS TABLE(
            request_id uuid,object_id uuid,object_key text,
            provider_version_id text,size bigint,digest text,
            content_type text,attempt_count smallint,lease_token uuid
        )
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE gate_enabled boolean;
                exhausted_item record;
        BEGIN
            IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50
               OR p_lease_seconds IS NULL
               OR p_lease_seconds NOT BETWEEN 30 AND 900 THEN
                RAISE EXCEPTION 'Invalid B2 deletion lease request'
                    USING ERRCODE='22023';
            END IF;
            SELECT enabled INTO STRICT gate_enabled
              FROM vervfy_b2.account_deletion_gate WHERE singleton;
            IF NOT gate_enabled THEN
                RAISE EXCEPTION 'B2 account deletion is disabled'
                    USING ERRCODE='55000';
            END IF;

            FOR exhausted_item IN
                SELECT i.request_id,i.object_id,i.recovery_approval_id,
                       i.recovery_attempts,i.attempt_count
                  FROM vervfy_b2.account_deletion_items i
                 WHERE (
                       i.status IN ('pending','retry')
                       OR (
                           i.status IN ('leased','deleting','verifying')
                           AND i.lease_expires_at<=pg_catalog.clock_timestamp()
                       )
                 )
                   AND (
                       (
                           i.attempt_count>=100
                           AND (
                               i.recovery_approval_id IS NULL
                               OR NOT EXISTS(
                                   SELECT 1
                                     FROM vervfy_b2.account_deletion_recovery_approvals a
                                    WHERE a.id=i.recovery_approval_id
                                      AND a.request_id=i.request_id
                                      AND a.object_id=i.object_id
                                      AND a.status='approved'
                                      AND a.attempts_used<a.attempt_limit
                                      AND i.recovery_attempts<{MAX_RECOVERY_ATTEMPTS}
                               )
                           )
                       )
                       OR (
                           i.recovery_approval_id IS NOT NULL
                           AND (
                               i.recovery_attempts>={MAX_RECOVERY_ATTEMPTS}
                               OR NOT EXISTS(
                                   SELECT 1
                                     FROM vervfy_b2.account_deletion_recovery_approvals a
                                    WHERE a.id=i.recovery_approval_id
                                      AND a.request_id=i.request_id
                                      AND a.object_id=i.object_id
                                      AND a.status='approved'
                                      AND a.attempts_used<a.attempt_limit
                                      AND a.owner=(
                                          SELECT r.owner
                                            FROM vervfy_b2.account_deletion_requests r
                                           WHERE r.id=i.request_id
                                      )
                                      AND a.object_key=i.object_key
                                      AND a.provider_version_id=i.provider_version_id
                                      AND a.size=i.size AND a.digest=i.digest
                                      AND a.content_type=i.content_type
                               )
                           )
                       )
                   )
                 FOR UPDATE OF i SKIP LOCKED
            LOOP
                UPDATE vervfy_b2.account_deletion_items
                   SET status='held',lease_token=NULL,lease_expires_at=NULL,
                       failure_code='manual_review',
                       recovery_approval_id=NULL,
                       updated_at=pg_catalog.clock_timestamp()
                 WHERE request_id=exhausted_item.request_id
                   AND object_id=exhausted_item.object_id;
                IF exhausted_item.recovery_approval_id IS NOT NULL THEN
                    UPDATE vervfy_b2.account_deletion_recovery_approvals
                       SET status=CASE
                              WHEN exhausted_item.recovery_attempts
                                     >= {MAX_RECOVERY_ATTEMPTS}
                                OR exhausted_item.attempt_count>=100
                              THEN 'exhausted' ELSE 'stopped' END,
                           finished_at=pg_catalog.clock_timestamp()
                     WHERE id=exhausted_item.recovery_approval_id
                       AND status='approved';
                    INSERT INTO vervfy_b2.account_deletion_recovery_events(
                        approval_id,event_type,actor,attempt_number,failure_code
                    )
                    SELECT id,
                           CASE
                               WHEN exhausted_item.recovery_attempts
                                      >= {MAX_RECOVERY_ATTEMPTS}
                                 OR exhausted_item.attempt_count>=100
                               THEN 'exhausted' ELSE 'stopped' END,
                           session_user,attempts_used,'attempt_limit_reached'
                      FROM vervfy_b2.account_deletion_recovery_approvals
                     WHERE id=exhausted_item.recovery_approval_id;
                END IF;
                PERFORM vervfy_b2.refresh_account_deletion_request(
                    exhausted_item.request_id
                );
            END LOOP;

            RETURN QUERY
            WITH candidates AS (
                SELECT i.request_id,i.object_id,a.id AS approval_id
                  FROM vervfy_b2.account_deletion_items i
                  JOIN vervfy_b2.account_deletion_requests r
                    ON r.id=i.request_id
                  LEFT JOIN vervfy_b2.account_deletion_recovery_approvals a
                    ON a.id=i.recovery_approval_id
                   AND a.request_id=i.request_id
                   AND a.object_id=i.object_id
                   AND a.status='approved'
                   AND a.owner=r.owner
                   AND a.object_key=i.object_key
                   AND a.provider_version_id=i.provider_version_id
                   AND a.size=i.size AND a.digest=i.digest
                   AND a.content_type=i.content_type
                   AND vervfy_storage._b2_recovery_identity_matches(
                       i.object_id,r.owner,i.provider_version_id,i.size,
                       i.digest,i.content_type
                   )
                 WHERE r.status IN ('pending','processing','held')
                   AND r.owner NOT IN ('{PROTECTED_OWNER}','{OWNER_A}')
                   AND i.source_state='ready'
                   AND (
                       (i.recovery_approval_id IS NULL AND i.attempt_count<100)
                       OR (
                           a.id IS NOT NULL
                           AND i.recovery_attempts<{MAX_RECOVERY_ATTEMPTS}
                           AND a.attempts_used<a.attempt_limit
                       )
                   )
                   AND (
                       (
                           i.status IN ('pending','retry')
                           AND i.next_attempt_at<=pg_catalog.clock_timestamp()
                       )
                       OR (
                           i.status IN ('leased','deleting','verifying')
                           AND i.lease_expires_at<=pg_catalog.clock_timestamp()
                       )
                   )
                 ORDER BY i.next_attempt_at,i.created_at,i.request_id,i.object_id
                 LIMIT p_limit
                 FOR UPDATE OF i SKIP LOCKED
            ),
            recovery_claims AS (
                UPDATE vervfy_b2.account_deletion_recovery_approvals a
                   SET attempts_used=a.attempts_used+1
                  FROM candidates c
                 WHERE a.id=c.approval_id
                RETURNING a.id,a.attempts_used
            ),
            claim_events AS (
                INSERT INTO vervfy_b2.account_deletion_recovery_events(
                    approval_id,event_type,actor,attempt_number
                )
                SELECT id,'attempt_claimed',session_user,attempts_used
                  FROM recovery_claims
                RETURNING approval_id
            ),
            claimed AS (
                UPDATE vervfy_b2.account_deletion_items i
                   SET status='leased',
                       lease_token=pg_catalog.gen_random_uuid(),
                       lease_expires_at=pg_catalog.clock_timestamp()
                           +pg_catalog.make_interval(secs=>p_lease_seconds),
                       attempt_count=CASE
                           WHEN c.approval_id IS NULL THEN i.attempt_count+1
                           ELSE i.attempt_count END,
                       recovery_attempts=CASE
                           WHEN c.approval_id IS NOT NULL
                           THEN i.recovery_attempts+1
                           ELSE i.recovery_attempts END,
                       last_attempt_at=pg_catalog.clock_timestamp(),
                       failure_code=CASE
                           WHEN i.status IN ('leased','deleting','verifying')
                           THEN 'lease_expired' ELSE i.failure_code END,
                       updated_at=pg_catalog.clock_timestamp()
                  FROM candidates c
                 WHERE i.request_id=c.request_id AND i.object_id=c.object_id
                RETURNING i.*
            ),
            request_updates AS (
                UPDATE vervfy_b2.account_deletion_requests r
                   SET status='processing',updated_at=pg_catalog.clock_timestamp()
                 WHERE r.id IN (SELECT DISTINCT c.request_id FROM claimed c)
                   AND r.status IN ('pending','processing','held')
                RETURNING r.id
            )
            SELECT c.request_id,c.object_id,c.object_key,c.provider_version_id,
                   c.size,c.digest,c.content_type,c.attempt_count,c.lease_token
              FROM claimed c
              JOIN request_updates u ON u.id=c.request_id;
        END
        $b2$
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.retry_account_deletion_item(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid,
            p_failure_code text,p_retry_seconds integer
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE item vervfy_b2.account_deletion_items%ROWTYPE;
                approval vervfy_b2.account_deletion_recovery_approvals%ROWTYPE;
                next_status text;
                recovery_pointer uuid;
        BEGIN
            IF p_failure_code IS NULL OR p_failure_code NOT IN (
                'provider_timeout','provider_rejected','unexpected_version',
                'incomplete_listing','identity_mismatch','database_conflict',
                'lease_expired','manual_review'
            ) OR p_retry_seconds IS NULL OR p_retry_seconds NOT BETWEEN 5 AND 86400 THEN
                RAISE EXCEPTION 'Invalid B2 deletion retry metadata'
                    USING ERRCODE='22023';
            END IF;
            SELECT * INTO item FROM vervfy_b2.account_deletion_items
             WHERE request_id=p_request_id AND object_id=p_object_id
             FOR UPDATE;
            IF NOT FOUND OR item.status NOT IN ('leased','deleting','verifying')
               OR item.lease_token IS DISTINCT FROM p_lease_token THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
            recovery_pointer:=item.recovery_approval_id;
            IF recovery_pointer IS NOT NULL THEN
                SELECT * INTO approval
                  FROM vervfy_b2.account_deletion_recovery_approvals
                 WHERE id=recovery_pointer AND status='approved'
                 FOR UPDATE;
                IF NOT FOUND
                   OR item.recovery_attempts>={MAX_RECOVERY_ATTEMPTS}
                   OR approval.attempts_used>=approval.attempt_limit THEN
                    next_status:='held';
                    UPDATE vervfy_b2.account_deletion_recovery_approvals
                       SET status='exhausted',
                           finished_at=pg_catalog.clock_timestamp()
                     WHERE id=recovery_pointer AND status='approved';
                    INSERT INTO vervfy_b2.account_deletion_recovery_events(
                        approval_id,event_type,actor,attempt_number,failure_code
                    )
                    SELECT id,'exhausted',session_user,attempts_used,p_failure_code
                      FROM vervfy_b2.account_deletion_recovery_approvals
                     WHERE id=recovery_pointer;
                ELSE
                    next_status:='retry';
                    INSERT INTO vervfy_b2.account_deletion_recovery_events(
                        approval_id,event_type,actor,attempt_number,failure_code
                    ) VALUES(
                        recovery_pointer,'retry_scheduled',session_user,
                        item.recovery_attempts,p_failure_code
                    );
                END IF;
            ELSE
                next_status:=CASE WHEN item.attempt_count>=100
                                  THEN 'held' ELSE 'retry' END;
            END IF;

            UPDATE vervfy_b2.account_deletion_items
               SET status=next_status,
                   next_attempt_at=pg_catalog.clock_timestamp()
                       +pg_catalog.make_interval(secs=>p_retry_seconds),
                   lease_token=NULL,lease_expires_at=NULL,
                   failure_code=CASE
                       WHEN next_status='held' THEN 'manual_review'
                       ELSE p_failure_code END,
                   recovery_approval_id=CASE
                       WHEN next_status='held' THEN NULL
                       ELSE recovery_approval_id END,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id;
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
        END
        $b2$
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.hold_account_deletion_item(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid,
            p_failure_code text
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE item vervfy_b2.account_deletion_items%ROWTYPE;
                approval_id uuid;
        BEGIN
            IF p_failure_code IS NULL OR p_failure_code NOT IN (
                'provider_rejected','unexpected_version','incomplete_listing',
                'identity_mismatch','database_conflict','manual_review'
            ) THEN
                RAISE EXCEPTION 'Invalid B2 deletion hold reason'
                    USING ERRCODE='22023';
            END IF;
            SELECT * INTO item FROM vervfy_b2.account_deletion_items
             WHERE request_id=p_request_id AND object_id=p_object_id
             FOR UPDATE;
            IF NOT FOUND OR item.status NOT IN ('leased','deleting','verifying')
               OR item.lease_token IS DISTINCT FROM p_lease_token THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
            approval_id:=item.recovery_approval_id;
            UPDATE vervfy_b2.account_deletion_items
               SET status='held',lease_token=NULL,lease_expires_at=NULL,
                   failure_code=p_failure_code,recovery_approval_id=NULL,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id;
            IF approval_id IS NOT NULL THEN
                UPDATE vervfy_b2.account_deletion_recovery_approvals
                   SET status='stopped',finished_at=pg_catalog.clock_timestamp()
                 WHERE id=approval_id AND status='approved';
                INSERT INTO vervfy_b2.account_deletion_recovery_events(
                    approval_id,event_type,actor,attempt_number,failure_code
                )
                SELECT id,'held',session_user,item.recovery_attempts,p_failure_code
                  FROM vervfy_b2.account_deletion_recovery_approvals
                 WHERE id=approval_id;
            END IF;
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
        END
        $b2$
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.mark_account_deletion_done(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE approval_id uuid;
                recovery_count smallint;
        BEGIN
            UPDATE vervfy_b2.account_deletion_items
               SET status='done',verified_absent_at=pg_catalog.clock_timestamp(),
                   lease_token=NULL,lease_expires_at=NULL,failure_code=NULL,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id
               AND status='verifying' AND source_state='ready'
               AND lease_token=p_lease_token
               AND lease_expires_at>pg_catalog.clock_timestamp()
            RETURNING recovery_approval_id,recovery_attempts
                 INTO approval_id,recovery_count;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
            IF approval_id IS NOT NULL THEN
                UPDATE vervfy_b2.account_deletion_recovery_approvals
                   SET status='completed',finished_at=pg_catalog.clock_timestamp()
                 WHERE id=approval_id AND request_id=p_request_id
                   AND object_id=p_object_id AND status='approved';
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'B2 recovery approval changed'
                        USING ERRCODE='55000';
                END IF;
                INSERT INTO vervfy_b2.account_deletion_recovery_events(
                    approval_id,event_type,actor,attempt_number
                ) VALUES(
                    approval_id,'completed',session_user,recovery_count
                );
            END IF;
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
        END
        $b2$
    """)

    op.execute(f"""
        CREATE OR REPLACE FUNCTION vervfy_b2.approve_account_deletion_recovery(
            p_request_id uuid,p_object_id uuid,
            p_approval_reference text,p_reason text
        ) RETURNS uuid
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE
            item vervfy_b2.account_deletion_items%ROWTYPE;
            owner_id text;
            approval_id uuid;
            remaining smallint;
            original_failure text;
        BEGIN
            IF session_user<>'{MIGRATOR}'
               OR p_request_id IS NULL OR p_object_id IS NULL
               OR p_approval_reference IS NULL
               OR length(btrim(p_approval_reference)) NOT BETWEEN 1 AND 200
               OR p_approval_reference ~ '[[:cntrl:]]'
               OR p_reason IS NULL
               OR length(btrim(p_reason)) NOT BETWEEN 10 AND 1000 THEN
                RAISE EXCEPTION 'B2 recovery requires a reviewer approval'
                    USING ERRCODE='42501';
            END IF;
            SELECT owner INTO STRICT owner_id
              FROM vervfy_b2.account_deletion_requests
             WHERE id=p_request_id FOR UPDATE;
            SELECT * INTO STRICT item
              FROM vervfy_b2.account_deletion_items
             WHERE request_id=p_request_id AND object_id=p_object_id
             FOR UPDATE;
            IF owner_id IN ('{PROTECTED_OWNER}','{OWNER_A}')
               OR item.source_state IS DISTINCT FROM 'ready'
               OR item.status IS DISTINCT FROM 'held'
               OR item.failure_code IS NULL
               OR item.recovery_approval_id IS NOT NULL
               OR item.recovery_attempts>={MAX_RECOVERY_ATTEMPTS}
               OR item.object_key IS DISTINCT FROM 'media/'||p_object_id::text
               OR item.provider_version_id IS NULL
               OR item.provider_version_id='null'
               OR length(item.provider_version_id) NOT BETWEEN 1 AND 1024
               OR item.provider_version_id ~ '[[:cntrl:]]'
               OR NOT vervfy_storage._b2_recovery_identity_matches(
                   p_object_id,owner_id,item.provider_version_id,item.size,
                   item.digest,item.content_type
               ) THEN
                RAISE EXCEPTION 'B2 recovery item does not match its exact ready ledger identity'
                    USING ERRCODE='55000';
            END IF;

            original_failure:=item.failure_code;
            remaining:={MAX_RECOVERY_ATTEMPTS}-item.recovery_attempts;
            INSERT INTO vervfy_b2.account_deletion_recovery_approvals(
                request_id,object_id,owner,object_key,provider_version_id,
                size,digest,content_type,approved_by,approval_reference,
                reason,attempt_limit
            ) VALUES(
                p_request_id,p_object_id,owner_id,item.object_key,
                item.provider_version_id,item.size,item.digest,item.content_type,
                session_user,btrim(p_approval_reference),btrim(p_reason),remaining
            ) RETURNING id INTO approval_id;
            UPDATE vervfy_b2.account_deletion_items
               SET status='retry',next_attempt_at=pg_catalog.clock_timestamp(),
                   failure_code=NULL,recovery_approval_id=approval_id,
                   lease_token=NULL,lease_expires_at=NULL,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id;
            INSERT INTO vervfy_b2.account_deletion_recovery_events(
                approval_id,event_type,actor,attempt_number,failure_code
            ) VALUES(
                approval_id,'approved',session_user,item.recovery_attempts,
                original_failure
            );
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
            RETURN approval_id;
        END
        $b2$
    """)

    for signature in (
        "vervfy_b2.claim_account_deletion_items(integer,integer)",
        "vervfy_b2.retry_account_deletion_item(uuid,uuid,uuid,text,integer)",
        "vervfy_b2.hold_account_deletion_item(uuid,uuid,uuid,text)",
        "vervfy_b2.mark_account_deletion_done(uuid,uuid,uuid)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {B2_WORKER}")
        op.execute(
            f"REVOKE EXECUTE ON FUNCTION {signature} FROM {APP_RUNTIME}"
        )
    op.execute("""
        REVOKE ALL ON FUNCTION
          vervfy_b2.approve_account_deletion_recovery(uuid,uuid,text,text)
          FROM PUBLIC
    """)
    op.execute(f"""
        GRANT EXECUTE ON FUNCTION
          vervfy_b2.approve_account_deletion_recovery(uuid,uuid,text,text)
          TO {MIGRATOR}
    """)
    op.execute(f"""
        REVOKE EXECUTE ON FUNCTION
          vervfy_b2.approve_account_deletion_recovery(uuid,uuid,text,text)
          FROM {APP_RUNTIME},{B2_WORKER}
    """)
    op.execute("RESET ROLE")

    _require_function_identity(
        bind,"vervfy_storage","approve_cleanup_recovery","uuid, text, text",
        STORAGE_OWNER,MIGRATOR
    )
    _require_function_identity(
        bind,"vervfy_b2","approve_account_deletion_recovery",
        "uuid, uuid, text, text",B2_OWNER,MIGRATOR
    )
    _require_reviewer_function(
        bind,"vervfy_storage","approve_cleanup_recovery",
        "uuid, text, text",STORAGE_WORKER
    )
    _require_reviewer_function(
        bind,"vervfy_b2","approve_account_deletion_recovery",
        "uuid, uuid, text, text",B2_WORKER
    )
    _require_b2_identity_helper(bind)
    for name, signature in (
        ("claim_next_cleanup",""),
        ("complete_cleanup","uuid, uuid"),
        ("retry_cleanup","uuid, uuid, text"),
    ):
        _require_function_identity(
            bind,"vervfy_storage",name,signature,STORAGE_OWNER,STORAGE_WORKER
        )
    for name, signature in (
        ("claim_account_deletion_items","integer, integer"),
        ("retry_account_deletion_item","uuid, uuid, uuid, text, integer"),
        ("hold_account_deletion_item","uuid, uuid, uuid, text"),
        ("mark_account_deletion_done","uuid, uuid, uuid"),
    ):
        _require_function_identity(
            bind,"vervfy_b2",name,signature,B2_OWNER,B2_WORKER
        )

    storage_claim_definition = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_storage.claim_next_cleanup()'::regprocedure
        )
    """)).scalar_one()
    compact_storage_claim = "".join(storage_claim_definition.split())
    if (
        f"IFsession_user<>'{STORAGE_WORKER}'THEN" not in compact_storage_claim
        or "IFNOTvervfy_storage.cleanup_gate_is_open()THENRETURN;ENDIF;"
        not in compact_storage_claim
    ):
        raise RuntimeError("0066 Supabase claim worker/gate guard postflight failed")

    old_replay = bind.execute(sa.text("""
        SELECT pg_catalog.to_regprocedure(
            'vervfy_b2.requeue_account_deletion_item(uuid,uuid)'
        ) IS NULL
    """)).scalar_one()
    if not old_replay:
        raise RuntimeError("0066 old B2 replay function remains available")
    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0066 changed a physical deletion gate")


def downgrade():
    raise RuntimeError(
        "0066 is forward-only; retain recovery approvals, audit history, "
        "and bounded cleanup eligibility"
    )
