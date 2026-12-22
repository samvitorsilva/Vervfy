"""Persist upload digests and safely reconcile abandoned allocations."""

import sqlalchemy as sa

from alembic import op

revision = "0051_supabase_upload_recon"
down_revision = "0050_upload_retry_backoff"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
APP_RUNTIME = "app_runtime"
EXPOSED = ("anon", "authenticated", "service_role")
SCHEMA = "vervfy_storage"
FUNCTIONS = (
    "reserve_sized_upload_object(text,text,bigint,text,bigint)",
    "reuse_upload_reservation(text,text,bigint,text)",
    "bind_upload_digest(uuid,uuid,text)",
    "mark_upload_mismatch(uuid,uuid)",
)
REPLACED_FUNCTIONS = (
    "advance_upload(uuid,uuid,text)",
    "complete_recording_storage(text,uuid)",
)


def _restrict_replaced_function_access(bind):
    quote = bind.dialect.identifier_preparer.quote
    roles = bind.execute(
        sa.text("""
            SELECT DISTINCT role.rolname
            FROM unnest(CAST(:signatures AS regprocedure[]))
                 AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function ON function.oid=wanted.signature
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    function.proacl,
                    pg_catalog.acldefault('f'::"char",function.proowner)
                )
            ) AS acl
            JOIN pg_catalog.pg_roles AS role ON role.oid=acl.grantee
            WHERE role.rolname NOT IN (:owner, :runtime)
        """),
        {
            "owner": OWNER,
            "runtime": APP_RUNTIME,
            "signatures": [
                f"{SCHEMA}.{signature}" for signature in REPLACED_FUNCTIONS
            ],
        },
    ).scalars().all()
    for signature in REPLACED_FUNCTIONS:
        name = f"{SCHEMA}.{signature}"
        op.execute(f"REVOKE ALL ON FUNCTION {name} FROM PUBLIC CASCADE")
        for role in roles:
            op.execute(
                f"REVOKE ALL ON FUNCTION {name} FROM {quote(role)} CASCADE"
            )
        op.execute(
            f"REVOKE ALL PRIVILEGES ON FUNCTION {name} "
            f"FROM {APP_RUNTIME} CASCADE"
        )
        op.execute(f"GRANT EXECUTE ON FUNCTION {name} TO {APP_RUNTIME}")


def _validate_replaced_function_acls(bind):
    rows = bind.execute(
        sa.text("""
            SELECT signature::regprocedure::text AS signature,
                   pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                   COALESCE(
                       array_agg(DISTINCT
                           COALESCE(grantee.rolname,'PUBLIC') || ':' ||
                           acl.privilege_type || ':' ||
                           acl.is_grantable::text
                       ) FILTER (WHERE acl.grantee IS DISTINCT FROM function.proowner),
                       ARRAY[]::text[]
                   ) AS direct_acl,
                   COALESCE(
                       array_agg(DISTINCT role.rolname ORDER BY role.rolname)
                       FILTER (
                           WHERE NOT role.rolsuper
                             AND pg_catalog.has_function_privilege(
                                 role.oid,function.oid,'EXECUTE'
                             )
                       ),
                       ARRAY[]::name[]
                   ) AS effective_roles
            FROM unnest(CAST(:signatures AS regprocedure[]))
                 AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function ON function.oid=signature
            CROSS JOIN pg_catalog.pg_roles AS role
            LEFT JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    function.proacl,
                    pg_catalog.acldefault('f'::"char",function.proowner)
                )
            ) AS acl ON true
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            GROUP BY function.oid,wanted.signature
        """),
        {
            "signatures": [
                f"{SCHEMA}.{signature}" for signature in REPLACED_FUNCTIONS
            ],
        },
    ).mappings().all()
    if len(rows) != len(REPLACED_FUNCTIONS) or any(
        row["owner"] != OWNER
        or set(row["direct_acl"]) != {f"{APP_RUNTIME}:EXECUTE:false"}
        or set(row["effective_roles"]) != {OWNER, APP_RUNTIME}
        for row in rows
    ):
        raise RuntimeError(
            "0051 replaced upload function ACLs must be exact and non-grantable"
        )


def _validate_replaced_function_definitions(bind):
    rows = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                   function.prosecdef AS security_definer,
                   function.proconfig,
                   pg_catalog.has_function_privilege(
                       :runtime,function.oid,'EXECUTE'
                   ) AS runtime_execute
            FROM unnest(CAST(:signatures AS regprocedure[]))
                 AS wanted(signature)
            JOIN pg_catalog.pg_proc AS function ON function.oid=wanted.signature
        """),
        {
            "runtime": APP_RUNTIME,
            "signatures": [
                f"{SCHEMA}.{signature}" for signature in REPLACED_FUNCTIONS
            ],
        },
    ).mappings().all()
    if len(rows) != len(REPLACED_FUNCTIONS) or any(
        row["owner"] != OWNER
        or not row["security_definer"]
        or tuple(row["proconfig"] or ())
        != ("search_path=pg_catalog, pg_temp",)
        or not row["runtime_execute"]
        for row in rows
    ):
        raise RuntimeError(
            "0051 requires the reviewed owner, SECURITY DEFINER, search_path, "
            "and app_runtime access on replaced functions"
        )


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0051 requires the public application schema")
    _validate_replaced_function_definitions(bind)

    op.add_column(
        "objects",
        sa.Column("expected_sha256", sa.String(64), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "objects",
        sa.Column(
            "integrity_state",
            sa.String(16),
            nullable=False,
            server_default="unknown",
        ),
        schema=SCHEMA,
    )
    op.add_column(
        "objects",
        sa.Column("reconcile_lease_until", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.create_check_constraint(
        "ck_storage_objects_expected_sha256",
        "objects",
        "expected_sha256 IS NULL OR expected_sha256 ~ '^[a-f0-9]{64}$'",
        schema=SCHEMA,
    )
    op.create_check_constraint(
        "ck_storage_objects_integrity_state",
        "objects",
        "integrity_state IN ('unknown','verified','mismatch')",
        schema=SCHEMA,
    )
    op.create_index(
        "ix_storage_objects_reconciliation",
        "objects",
        [
            "tenant_id",
            "kind",
            "reserved_bytes",
            "expected_sha256",
            "state",
            "reconcile_lease_until",
        ],
        schema=SCHEMA,
    )

    op.execute(f"GRANT CREATE ON SCHEMA {SCHEMA} TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.reserve_sized_upload_object(
            p_kind text,p_extension text,p_bytes bigint,p_sha256 text,p_limit bigint
        ) RETURNS TABLE(object_id uuid,object_path text,upload_token uuid)
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
                allocation record;
        BEGIN
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{{1,32}}$'
               OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor)
               OR p_sha256 IS NULL OR p_sha256 !~ '^[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION 'Invalid upload reservation'
                    USING ERRCODE='22023';
            END IF;
            SELECT * INTO STRICT allocation
            FROM {SCHEMA}.reserve_sized_object(
                p_kind,p_extension,p_bytes,p_limit
            );
            UPDATE {SCHEMA}.objects SET
                expected_sha256=p_sha256,
                integrity_state=CASE
                    WHEN state='ready' AND upload_verified
                    THEN 'verified' ELSE integrity_state END
            WHERE id=allocation.object_id AND tenant_id=actor
              AND reservation_token=allocation.upload_token
              AND state='reserved';
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Upload reservation changed state'
                    USING ERRCODE='55000';
            END IF;
            RETURN QUERY SELECT allocation.object_id,
                                allocation.object_path,
                                allocation.upload_token;
        END
        $$;
    """)
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.reuse_upload_reservation(
            p_kind text,p_extension text,p_bytes bigint,p_sha256 text
        ) RETURNS TABLE(object_id uuid,object_path text,upload_token uuid)
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
                allocation record;
        BEGIN
            IF actor IS NULL OR actor !~ '^[A-Za-z0-9_-]{{1,32}}$'
               OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=actor)
               OR p_kind IS NULL
               OR p_kind NOT IN (
                    'audio','track-cover','album-cover','artist-photo','staged-audio'
               )
               OR p_extension IS NULL OR p_extension !~ '^[a-z0-9]{{1,5}}$'
               OR p_bytes IS NULL OR p_bytes<=0
               OR p_sha256 IS NULL OR p_sha256 !~ '^[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION 'Invalid upload reconciliation request'
                    USING ERRCODE='22023';
            END IF;
            SELECT object.id,object.path,object.reservation_token
            INTO allocation
            FROM {SCHEMA}.objects AS object
            WHERE object.tenant_id=actor
              AND object.classification='managed'
              AND object.kind=p_kind
              AND object.reserved_bytes=p_bytes
              AND object.expected_sha256=p_sha256
              AND object.integrity_state='unknown'
              AND object.state IN ('reserved','uploading','hold')
              AND (object.reconcile_lease_until IS NULL
                   OR object.reconcile_lease_until<=clock_timestamp())
              AND object.created_at<=clock_timestamp()-interval '10 minutes'
              AND right(object.path,length(p_extension)+1)='.'||p_extension
              AND NOT {SCHEMA}._has_references(object.path)
              AND NOT EXISTS(
                  SELECT 1 FROM {SCHEMA}.recording_claims AS claim
                  WHERE claim.object_id=object.id
              )
            ORDER BY object.created_at,object.id
            LIMIT 1
            FOR UPDATE SKIP LOCKED;
            IF NOT FOUND THEN RETURN; END IF;
            UPDATE {SCHEMA}.objects SET
                state='uploading',
                reconcile_lease_until=clock_timestamp()+interval '5 minutes'
            WHERE id=allocation.id AND tenant_id=actor
              AND reservation_token=allocation.reservation_token
              AND state IN ('reserved','uploading','hold');
            IF NOT FOUND THEN RETURN; END IF;
            RETURN QUERY SELECT allocation.id,allocation.path::text,
                                allocation.reservation_token;
        END
        $$;
    """)
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.bind_upload_digest(
            p_object uuid,p_token uuid,p_sha256 text
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
        BEGIN
            IF actor IS NULL OR p_object IS NULL OR p_token IS NULL
               OR p_sha256 IS NULL OR p_sha256 !~ '^[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION 'Invalid upload digest binding'
                    USING ERRCODE='22023';
            END IF;
            UPDATE {SCHEMA}.objects SET expected_sha256=p_sha256
            WHERE id=p_object AND tenant_id=actor
              AND reservation_token=p_token
              AND state IN ('reserved','uploading','hold','ready')
              AND (expected_sha256 IS NULL OR expected_sha256=p_sha256);
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Upload digest binding denied'
                    USING ERRCODE='42501';
            END IF;
        END
        $$;
    """)
    op.execute(f"""
        CREATE FUNCTION {SCHEMA}.mark_upload_mismatch(
            p_object uuid,p_token uuid
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
        BEGIN
            UPDATE {SCHEMA}.objects SET
                state='hold',integrity_state='mismatch',
                reconcile_lease_until=NULL
            WHERE id=p_object AND tenant_id=actor
              AND reservation_token=p_token
              AND classification='managed'
              AND expected_sha256 IS NOT NULL
              AND state IN ('uploading','hold');
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Upload mismatch quarantine denied'
                    USING ERRCODE='42501';
            END IF;
            PERFORM {SCHEMA}._queue(p_object,actor);
        END
        $$;
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {SCHEMA}.advance_upload(
            p_object uuid,p_token uuid,p_next text
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE obj {SCHEMA}.objects%ROWTYPE;
                actor text:=current_setting('app.current_user_id',true);
        BEGIN
            SELECT * INTO STRICT obj FROM {SCHEMA}.objects
            WHERE id=p_object FOR UPDATE;
            IF obj.tenant_id IS DISTINCT FROM actor
               OR p_token IS NULL
               OR obj.reservation_token IS DISTINCT FROM p_token
               OR obj.classification<>'managed' THEN
                RAISE EXCEPTION 'Storage reservation denied'
                    USING ERRCODE='42501';
            END IF;
            IF p_next='uploading' AND obj.state='reserved' THEN
                UPDATE {SCHEMA}.objects SET
                    state='uploading',
                    reconcile_lease_until=clock_timestamp()+interval '5 minutes'
                WHERE id=p_object;
            ELSIF p_next='ready' AND obj.state='uploading' THEN
                UPDATE {SCHEMA}.objects SET
                    state='ready',upload_verified=true,integrity_state='verified',
                    reconcile_lease_until=NULL
                WHERE id=p_object;
            ELSIF p_next='ready' AND obj.state='ready'
                  AND obj.upload_verified
                  AND obj.integrity_state='verified' THEN
                RETURN;
            ELSIF p_next='hold' AND obj.state IN ('reserved','uploading') THEN
                UPDATE {SCHEMA}.objects SET
                    state='hold',reconcile_lease_until=NULL
                WHERE id=p_object;
                PERFORM {SCHEMA}._queue(p_object,obj.tenant_id);
            ELSE
                RAISE EXCEPTION 'Storage transition denied'
                    USING ERRCODE='55000';
            END IF;
        END
        $$;
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {SCHEMA}.complete_recording_storage(
            p_content text,p_lease uuid
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
                claim_row {SCHEMA}.recording_claims%ROWTYPE;
                obj {SCHEMA}.objects%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT claim_row FROM {SCHEMA}.recording_claims
            WHERE tenant_id=actor AND content_id=p_content FOR UPDATE;
            IF claim_row.lease_token IS DISTINCT FROM p_lease
               OR claim_row.lease_expires_at<=clock_timestamp() THEN
                RAISE EXCEPTION 'Recording upload lease denied'
                    USING ERRCODE='42501';
            END IF;
            IF claim_row.provider_id='supabase' THEN
                SELECT * INTO STRICT obj FROM {SCHEMA}.objects
                WHERE id=claim_row.object_id FOR UPDATE;
                IF obj.tenant_id IS DISTINCT FROM actor
                   OR obj.path IS DISTINCT FROM claim_row.object_path
                   OR obj.reservation_token IS DISTINCT FROM claim_row.reservation_token THEN
                    RAISE EXCEPTION 'Storage allocation requires reconciliation'
                        USING ERRCODE='55000';
                END IF;
                IF obj.state='uploading' THEN
                    UPDATE {SCHEMA}.objects SET
                        state='ready',upload_verified=true,
                        integrity_state=CASE
                            WHEN expected_sha256 IS NOT NULL
                            THEN 'verified' ELSE integrity_state END,
                        reconcile_lease_until=NULL
                    WHERE id=claim_row.object_id;
                ELSIF obj.state<>'ready' OR NOT obj.upload_verified THEN
                    RAISE EXCEPTION 'Storage upload is not verified'
                        USING ERRCODE='55000';
                ELSE
                    UPDATE {SCHEMA}.objects SET
                        integrity_state=CASE
                            WHEN expected_sha256 IS NOT NULL
                            THEN 'verified' ELSE integrity_state END
                    WHERE id=claim_row.object_id;
                END IF;
            ELSIF claim_row.provider_id='b2' THEN
                IF NOT EXISTS(
                    SELECT 1 FROM vervfy_b2.objects
                    WHERE id=claim_row.object_id AND owner=actor
                      AND size=claim_row.size_bytes
                      AND digest=claim_row.sha256
                      AND content_type=claim_row.content_type
                      AND state='ready' AND version IS NOT NULL AND version<>'null'
                ) THEN
                    RAISE EXCEPTION 'B2 upload is not verified'
                        USING ERRCODE='55000';
                END IF;
            END IF;
            UPDATE {SCHEMA}.recording_claims SET state='uploaded'
            WHERE tenant_id=actor AND content_id=p_content;
        END
        $$;
    """)

    _restrict_replaced_function_access(bind)

    for signature in FUNCTIONS:
        op.execute(
            f"REVOKE ALL ON FUNCTION {SCHEMA}.{signature} "
            f"FROM PUBLIC,{', '.join(EXPOSED)}"
        )
        op.execute(
            f"GRANT EXECUTE ON FUNCTION {SCHEMA}.{signature} TO {APP_RUNTIME}"
        )
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER}")
    _validate_replaced_function_acls(bind)

    verification = bind.execute(
        sa.text("""
        SELECT pg_catalog.pg_get_userbyid(function.proowner) AS function_owner,
               function.prosecdef AS security_definer,
               function.proconfig,
               pg_catalog.has_function_privilege(
                   :runtime,function.oid,'EXECUTE'
               ) AS runtime_execute,
               COALESCE(bool_or(acl.grantee=0
                   AND acl.privilege_type='EXECUTE'),false) AS public_execute,
               COALESCE(bool_or(acl.grantee IN (
                   'anon'::regrole,'authenticated'::regrole,'service_role'::regrole
               ) AND acl.privilege_type='EXECUTE'),false) AS exposed_execute
        FROM pg_catalog.pg_proc AS function
        LEFT JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(
                function.proacl,
                pg_catalog.acldefault('f'::"char",function.proowner)
            )
        ) AS acl ON true
        WHERE function.oid=ANY(CAST(:signatures AS regprocedure[]))
        GROUP BY function.oid
    """),
        {"runtime": APP_RUNTIME, "signatures": [f"{SCHEMA}.{s}" for s in FUNCTIONS]},
    ).mappings().all()
    if (
        len(verification) != len(FUNCTIONS)
        or any(
            row["function_owner"] != OWNER
            or not row["security_definer"]
            or tuple(row["proconfig"] or ())
            != ("search_path=pg_catalog, pg_temp",)
            or not row["runtime_execute"]
            or row["public_execute"]
            or row["exposed_execute"]
            for row in verification
        )
        or bind.execute(
            sa.text(
                "SELECT pg_catalog.has_schema_privilege(:owner,:schema,'CREATE')"
            ),
            {"owner": OWNER, "schema": SCHEMA},
        ).scalar_one()
    ):
        raise RuntimeError("0051 upload reconciliation function ACL verification failed")

    replaced_verification = bind.execute(
        sa.text("""
        SELECT pg_catalog.pg_get_userbyid(function.proowner) AS function_owner,
               function.prosecdef AS security_definer,
               function.proconfig,
               COALESCE(bool_or(
                   acl.grantee=0 AND acl.privilege_type='EXECUTE'
               ),false) AS public_execute,
               array_agg(DISTINCT role.rolname ORDER BY role.rolname)
                   FILTER (
                       WHERE NOT role.rolsuper
                         AND pg_catalog.has_function_privilege(
                             role.oid,function.oid,'EXECUTE'
                         )
                   ) AS effective_roles
        FROM unnest(CAST(:signatures AS regprocedure[])) AS wanted(signature)
        JOIN pg_catalog.pg_proc AS function ON function.oid=wanted.signature
        CROSS JOIN pg_catalog.pg_roles AS role
        LEFT JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(
                function.proacl,
                pg_catalog.acldefault('f'::"char",function.proowner)
            )
        ) AS acl ON true
        GROUP BY function.oid
    """),
        {
            "signatures": [
                f"{SCHEMA}.{signature}" for signature in REPLACED_FUNCTIONS
            ]
        },
    ).mappings().all()
    expected_roles = sorted((OWNER, APP_RUNTIME))
    if (
        len(replaced_verification) != len(REPLACED_FUNCTIONS)
        or any(
            row["function_owner"] != OWNER
            or not row["security_definer"]
            or tuple(row["proconfig"] or ())
            != ("search_path=pg_catalog, pg_temp",)
            or row["public_execute"]
            or sorted(row["effective_roles"] or ()) != expected_roles
            for row in replaced_verification
        )
    ):
        raise RuntimeError(
            "0051 replaced upload function ACL verification failed"
        )


def downgrade():
    raise RuntimeError(
        "0051 is forward-only; upload integrity and reconciliation history must survive"
    )
