"""Record allowlisted hold reasons and protect Supabase claims."""

import re

import sqlalchemy as sa
from alembic import op

revision = "0067_auditable_account_cleanup_holds"
down_revision = "0066_terminal_cleanup_recovery"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
STORAGE_OWNER = "vervfy_storage_lifecycle_owner"
B2_OWNER = "vervfy_b2_deletion_owner"
PROTECTED_OWNER = "b9bebd0b06e541d6889224e6e9fb88a6"
OWNER_A = "9db0e131461940ec9d3fc22654e13346"

STORAGE_ERROR_CODES = (
    "legacy_object",
    "object_reserved",
    "object_uploading",
    "object_on_hold",
    "unrecorded_hold_reason",
    "protected_tenant",
    "unsafe_object_state",
    "referenced",
    "lease_expired",
    "storage_unavailable",
    "storage_timeout",
    "storage_ambiguous",
    "storage_rejected",
    "storage_unknown",
    "manual_delete_confirmed",
)
B2_FAILURE_CODES = (
    "provider_timeout",
    "provider_rejected",
    "unexpected_version",
    "incomplete_listing",
    "identity_mismatch",
    "database_conflict",
    "lease_expired",
    "manual_review",
    "source_object_not_ready",
    "unrecorded_hold_reason",
)


def _replace_function_fragment(
    bind, signature, pattern, replacement, *, expected_count=1
):
    definition = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_functiondef(
                pg_catalog.to_regprocedure(:signature)
            )
        """),
        {"signature": signature},
    ).scalar_one_or_none()
    if definition is None:
        raise RuntimeError(f"0067 missing function {signature}")
    pattern = re.sub(r"\s+", "", pattern)
    matches = list(re.finditer(pattern, definition, flags=re.DOTALL))
    if len(matches) != expected_count:
        raise RuntimeError(
            f"0067 expected {expected_count} exact source fragment(s) "
            f"in {signature}; "
            f"found {len(matches)}"
        )
    op.execute(re.sub(
        pattern,replacement,definition,count=expected_count,flags=re.DOTALL
    ))


def _table_owner(bind, table):
    owner = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_userbyid(c.relowner)
              FROM pg_catalog.pg_class c
             WHERE c.oid=pg_catalog.to_regclass(:table)
        """),
        {"table": table},
    ).scalar_one_or_none()
    if owner is None:
        raise RuntimeError(f"0067 missing required table {table}")
    if not bind.execute(
        sa.text("SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')"),
        {"owner": owner},
    ).scalar_one():
        raise RuntimeError(
            f"0067 migration login cannot SET ROLE to table owner {owner}"
        )
    return owner


def _codes_sql(codes):
    return ",".join("'" + code.replace("'", "''") + "'" for code in codes)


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


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0067 requires PostgreSQL")
    identity = bind.execute(
        sa.text("SELECT session_user,current_user,current_database()")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, "postgres"):
        raise RuntimeError(
            "0067 must run through the direct vervfy_prod_migrator login"
        )
    revision_rows = bind.execute(
        sa.text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revision_rows != ["0066_terminal_cleanup_recovery"]:
        raise RuntimeError("0067 requires the exact 0066 Alembic revision")

    for role, schema in (
        (STORAGE_OWNER, "vervfy_storage"),
        (B2_OWNER, "vervfy_b2"),
    ):
        if not bind.execute(
            sa.text("SELECT pg_catalog.pg_has_role(current_user,:role,'SET')"),
            {"role": role},
        ).scalar_one():
            raise RuntimeError(f"0067 migration login cannot SET ROLE to {role}")
        if not bind.execute(
            sa.text("""
                SELECT pg_catalog.has_schema_privilege(:owner,:schema,'CREATE')
            """),
            {"owner": role, "schema": schema},
        ).scalar_one():
            raise RuntimeError(
                f"0067 requires temporary CREATE on schema {schema} for {role}"
            )

    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0067 requires both physical deletion gates closed")

    b2_items_owner = _table_owner(
        bind, "vervfy_b2.account_deletion_items"
    )
    cleanup_jobs_owner = _table_owner(
        bind, "vervfy_storage.cleanup_jobs"
    )
    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    unknown_storage_codes = bind.execute(
        sa.text("""
            SELECT count(*)
              FROM vervfy_storage.cleanup_jobs
             WHERE error_code IS NOT NULL
               AND error_code NOT IN (""" + _codes_sql(STORAGE_ERROR_CODES) + """)
        """)
    ).scalar_one()
    if unknown_storage_codes:
        raise RuntimeError(
            "0067 found cleanup error codes outside the reviewed allowlist"
        )

    # Historical rows with no recorded cause receive an explicit non-speculative
    # marker; queue status and provider objects are not changed.
    op.execute("""
        UPDATE vervfy_storage.cleanup_jobs
           SET error_code='unrecorded_hold_reason'
         WHERE state IN ('held','manual_review')
           AND error_code IS NULL
           AND exhaustion_reason IS NULL
    """)
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {cleanup_jobs_owner}")
    codes_sql = _codes_sql(STORAGE_ERROR_CODES)
    op.execute(f"""
        ALTER TABLE vervfy_storage.cleanup_jobs
            ADD CONSTRAINT cleanup_jobs_error_code_allowlist
            CHECK(error_code IS NULL OR error_code IN ({codes_sql}))
    """)
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {b2_items_owner}")
    old_constraints = bind.execute(sa.text("""
        SELECT conname
          FROM pg_catalog.pg_constraint
         WHERE conrelid='vervfy_b2.account_deletion_items'::regclass
           AND contype='c'
           AND pg_catalog.strpos(
               pg_catalog.pg_get_constraintdef(oid),'failure_code'
           )>0
    """)).scalars().all()
    if len(old_constraints) != 1:
        raise RuntimeError(
            "0067 expected exactly one B2 failure-code check constraint"
        )
    quoted_constraint = bind.dialect.identifier_preparer.quote(
        old_constraints[0]
    )
    op.execute(
        "ALTER TABLE vervfy_b2.account_deletion_items "
        f"DROP CONSTRAINT {quoted_constraint}"
    )
    op.execute(f"""
        ALTER TABLE vervfy_b2.account_deletion_items
            ADD CONSTRAINT account_deletion_items_failure_code_allowlist
            CHECK(failure_code IS NULL OR failure_code IN (
                {_codes_sql(B2_FAILURE_CODES)}
            ))
    """)
    op.execute("""
        UPDATE vervfy_b2.account_deletion_items
           SET failure_code='unrecorded_hold_reason'
         WHERE status='held' AND failure_code IS NULL
    """)
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    _replace_function_fragment(
        bind,
        "vervfy_storage.queue_account_storage_cleanup(text)",
        r"""INSERT\s+INTO\s+vervfy_storage\.cleanup_jobs\s*
            \(\s*object_id\s*,\s*requested_by\s*,\s*state\s*\)\s*
            SELECT\s+id\s*,\s*actor\s*,\s*
            CASE\s+WHEN\s+classification='legacy'\s*
            OR\s+state\s+IN\s*\('reserved','uploading','hold'\)\s*
            THEN\s+'held'\s+ELSE\s+'pending'\s+END""",
        """INSERT INTO vervfy_storage.cleanup_jobs(
                object_id,requested_by,state,error_code
            )
            SELECT id,actor,
                   CASE WHEN classification='legacy'
                          OR state IN ('reserved','uploading','hold')
                        THEN 'held' ELSE 'pending' END,
                   CASE WHEN classification='legacy' THEN 'legacy_object'
                        WHEN state='reserved' THEN 'object_reserved'
                        WHEN state='uploading' THEN 'object_uploading'
                        WHEN state='hold' THEN 'object_on_hold'
                        ELSE NULL END""",
    )
    _replace_function_fragment(
        bind,
        "vervfy_storage._queue(uuid,text)",
        r"""INSERT\s+INTO\s+vervfy_storage\.cleanup_jobs\s*
            \(\s*object_id\s*,\s*requested_by\s*,\s*state\s*\)\s*
            SELECT\s+id\s*,\s*p_actor\s*,\s*
            CASE\s+WHEN\s+classification='legacy'\s*
            OR\s+state\s+IN\s*\('reserved','uploading','hold'\)\s*
            THEN\s+'held'\s+ELSE\s+'pending'\s+END""",
        """INSERT INTO vervfy_storage.cleanup_jobs(
                object_id,requested_by,state,error_code
            )
            SELECT id,p_actor,
                   CASE WHEN classification='legacy'
                          OR state IN ('reserved','uploading','hold')
                        THEN 'held' ELSE 'pending' END,
                   CASE WHEN classification='legacy' THEN 'legacy_object'
                        WHEN state='reserved' THEN 'object_reserved'
                        WHEN state='uploading' THEN 'object_uploading'
                        WHEN state='hold' THEN 'object_on_hold'
                        ELSE NULL END""",
    )
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {B2_OWNER}")
    _replace_function_fragment(
        bind,
        "vervfy_b2.enqueue_account_deletion()",
        r"""INSERT\s+INTO\s+vervfy_b2\.account_deletion_items\s*
            \(\s*request_id\s*,\s*object_id\s*,\s*object_key\s*,\s*
            provider_version_id\s*,\s*size\s*,\s*digest\s*,\s*
            content_type\s*,\s*source_state\s*,\s*status\s*\)\s*
            SELECT\s+deletion_request_id\s*,\s*o\.id\s*,\s*
            'media/'\s*\|\|\s*o\.id::text\s*,\s*o\.version\s*,\s*o\.size\s*,\s*
            o\.digest\s*,\s*o\.content_type\s*,\s*o\.state\s*,\s*
            CASE\s+WHEN\s+o\.state='ready'\s+THEN\s+'pending'\s*
            ELSE\s+'held'\s+END""",
        """INSERT INTO vervfy_b2.account_deletion_items(
                request_id,object_id,object_key,provider_version_id,size,digest,
                content_type,source_state,status,failure_code
            )
            SELECT deletion_request_id,o.id,'media/'||o.id::text,o.version,o.size,o.digest,
                   o.content_type,o.state,
                   CASE WHEN o.state='ready' THEN 'pending' ELSE 'held' END,
                   CASE WHEN o.state='ready' THEN NULL
                        ELSE 'source_object_not_ready' END""",
    )
    _replace_function_fragment(
        bind,
        "vervfy_b2.claim_account_deletion_items(integer,integer)",
        r"failure_code\s*=\s*'manual_review'",
        "failure_code=COALESCE(failure_code,'manual_review')",
    )
    _replace_function_fragment(
        bind,
        "vervfy_b2.claim_account_deletion_items(integer,integer)",
        r"UPDATE\s+vervfy_b2\.account_deletion_items\s+SET\s+status='held'",
        "UPDATE vervfy_b2.account_deletion_items AS exhausted_target "
        "SET status='held'",
    )
    _replace_function_fragment(
        bind,
        "vervfy_b2.claim_account_deletion_items(integer,integer)",
        r"WHERE\s+request_id=exhausted_item\.request_id\s+AND\s+object_id=exhausted_item\.object_id",
        "WHERE exhausted_target.request_id=exhausted_item.request_id "
        "AND exhausted_target.object_id=exhausted_item.object_id",
    )
    _replace_function_fragment(
        bind,
        "vervfy_b2.retry_account_deletion_item(uuid,uuid,uuid,text,integer)",
        r"""failure_code\s*=\s*CASE\s*
            WHEN\s+next_status='held'\s+THEN\s+'manual_review'\s*
            ELSE\s+p_failure_code\s+END""",
        "failure_code=p_failure_code",
    )
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    _replace_function_fragment(
        bind,
        "vervfy_storage.claim_next_cleanup()",
        r"""WHERE\s+\(j\.state='pending'\s+AND\s+j\.available_at<=
            pg_catalog\.clock_timestamp\(\)\)\s+OR\s+
            \(j\.state='claimed'\s+AND\s+j\.lease_until<=
            pg_catalog\.clock_timestamp\(\)\)\s+
            ORDER\s+BY\s+j\.available_at\s*,\s*j\.object_id""",
        f"""WHERE (
                    (j.state='pending'
                     AND j.available_at<=pg_catalog.clock_timestamp())
                    OR
                    (j.state='claimed'
                     AND j.lease_until<=pg_catalog.clock_timestamp())
                )
                AND EXISTS (
                    SELECT 1 FROM vervfy_storage.objects protected_object
                     WHERE protected_object.id=j.object_id
                       AND protected_object.tenant_id NOT IN (
                           '{PROTECTED_OWNER}','{OWNER_A}'
                       )
                )
                ORDER BY j.available_at,j.object_id""",
    )
    _replace_function_fragment(
        bind,
        "vervfy_storage.claim_next_cleanup()",
        r"WHERE\s+id=candidate\s+FOR\s+UPDATE\s+SKIP\s+LOCKED",
        f"""WHERE id=candidate
                       AND tenant_id NOT IN ('{PROTECTED_OWNER}','{OWNER_A}')
                    FOR UPDATE SKIP LOCKED""",
    )
    for state, count in (
        ("manual_review", 2),
        ("held", 1),
        ("pending", 1),
        ("claimed", 1),
    ):
        _replace_function_fragment(
            bind,
            "vervfy_storage.claim_next_cleanup()",
            rf"UPDATE\s+vervfy_storage\.cleanup_jobs\s+SET\s+state='{state}'",
            f"UPDATE vervfy_storage.cleanup_jobs AS cleanup_job "
            f"SET state='{state}'",
            expected_count=count,
        )
    _replace_function_fragment(
        bind,
        "vervfy_storage.claim_next_cleanup()",
        r"WHERE\s+object_id=candidate",
        "WHERE cleanup_job.object_id=candidate",
        expected_count=5,
    )
    op.execute("RESET ROLE")

    op.execute(f"SET LOCAL ROLE {STORAGE_OWNER}")
    unaudited_storage_holds = bind.execute(sa.text("""
        SELECT count(*)
          FROM vervfy_storage.cleanup_jobs
         WHERE state IN ('held','manual_review')
           AND error_code IS NULL
           AND exhaustion_reason IS NULL
    """)).scalar_one()
    op.execute("RESET ROLE")
    op.execute(f"SET LOCAL ROLE {B2_OWNER}")
    unaudited_b2_holds = bind.execute(sa.text("""
        SELECT count(*)
          FROM vervfy_b2.account_deletion_items
         WHERE status='held' AND failure_code IS NULL
    """)).scalar_one()
    op.execute("RESET ROLE")
    if unaudited_storage_holds or unaudited_b2_holds:
        raise RuntimeError("0067 postflight found held rows without audit reasons")

    if _read_physical_gates(bind) != (False, False):
        raise RuntimeError("0067 changed a physical deletion gate")

    storage_queue = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_storage.queue_account_storage_cleanup(text)'::regprocedure
        )
    """)).scalar_one()
    storage_transition_queue = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_storage._queue(uuid,text)'::regprocedure
        )
    """)).scalar_one()
    storage_claim = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_storage.claim_next_cleanup()'::regprocedure
        )
    """)).scalar_one()
    b2_enqueue = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_b2.enqueue_account_deletion()'::regprocedure
        )
    """)).scalar_one()
    b2_claim = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_b2.claim_account_deletion_items(integer,integer)'::regprocedure
        )
    """)).scalar_one()
    b2_retry = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_b2.retry_account_deletion_item(uuid,uuid,uuid,text,integer)'::regprocedure
        )
    """)).scalar_one()
    for definition, expected, description in (
        (storage_queue, "object_reserved", "Supabase enqueue reasons"),
        (
            storage_transition_queue,
            "object_on_hold",
            "Supabase transition enqueue reasons",
        ),
        (storage_claim, PROTECTED_OWNER, "Supabase claim protected-owner guard"),
        (storage_claim, OWNER_A, "Supabase claim Owner A guard"),
        (b2_enqueue, "source_object_not_ready", "B2 enqueue hold reason"),
        (b2_claim, "COALESCE(failure_code,'manual_review')", "B2 exhaustion preservation"),
        (b2_retry, "failure_code=p_failure_code", "B2 retry reason preservation"),
    ):
        if expected not in "".join(definition.split()):
            raise RuntimeError(f"0067 postflight failed: {description}")
    storage_constraint = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_constraintdef(oid)
          FROM pg_catalog.pg_constraint
         WHERE conrelid='vervfy_storage.cleanup_jobs'::regclass
           AND conname='cleanup_jobs_error_code_allowlist'
    """)).scalar_one_or_none()
    if (
        storage_constraint is None
        or "unrecorded_hold_reason" not in storage_constraint
        or "manual_delete_confirmed" not in storage_constraint
    ):
        raise RuntimeError("0067 postflight failed: Supabase reason allowlist")


def downgrade():
    raise RuntimeError(
        "0067 is forward-only; cleanup hold audit reasons and claim guards "
        "must remain in force"
    )
