"""Restrict account and shared-cache tables with role-scoped RLS."""

import sqlalchemy as sa

from alembic import op
from supabase_role_memberships import assert_member_memberships, assert_role_memberships

revision = "0046_account_rls_remediation"
down_revision = "0045_recording_upload_recovery"
branch_labels = None
depends_on = None

OWNER = "vervfy_rls_data_owner"
EXPOSED_ROLES = ("anon", "authenticated", "service_role")
TABLES = (
    "users",
    "artist_images",
    "track_cover_cache",
    "auth_sessions",
    "alembic_version",
)


def _quote(bind, identifier):
    return bind.dialect.identifier_preparer.quote(identifier)


def _check_owner_role(bind):
    role = bind.execute(
        sa.text("""
            SELECT oid,rolcanlogin,rolsuper,rolbypassrls,rolcreatedb,
                   rolcreaterole,rolreplication,rolinherit
            FROM pg_catalog.pg_roles WHERE rolname=:role
        """),
        {"role": OWNER},
    ).first()
    if role is None or tuple(role[1:]) != (False, False, False, False, False, False, False):
        raise RuntimeError(
            f"Provision {OWNER} as NOLOGIN, NOINHERIT, NOSUPERUSER, "
            "NOBYPASSRLS, NOCREATEDB, NOCREATEROLE, NOREPLICATION"
        )

    migration_role = bind.exec_driver_sql("SELECT current_user").scalar_one()
    assert_role_memberships(
        bind,
        OWNER,
        [(migration_role, "postgres", False, False, True)],
    )
    assert_member_memberships(bind, OWNER, [])
    unexpected_member = bind.execute(
        sa.text("""
            SELECT r.rolname
            FROM pg_catalog.pg_roles r
            WHERE r.oid NOT IN (
                'postgres'::regrole,
                pg_catalog.to_regrole(:migration_role)
            )
              AND NOT r.rolsuper
              AND r.oid<>:owner_oid
              AND pg_catalog.pg_has_role(r.oid,:owner_oid,'MEMBER')
            LIMIT 1
        """),
        {"migration_role": migration_role, "owner_oid": role.oid},
    ).first()
    if unexpected_member is not None:
        raise RuntimeError(
            f"Unexpected role membership can access {OWNER}: "
            f"{unexpected_member.rolname}"
        )


def _check_tables(bind):
    current_user = bind.exec_driver_sql("SELECT current_user").scalar_one()
    rows = bind.execute(
        sa.text("""
            SELECT c.relname,pg_catalog.pg_get_userbyid(c.relowner) AS owner,
                   c.relrowsecurity,c.relforcerowsecurity
            FROM pg_catalog.pg_class c
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
            ORDER BY c.relname
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).mappings().all()
    if (
        len(rows) != len(TABLES)
        or any(
            row["owner"] != current_user
            or row["relrowsecurity"]
            or row["relforcerowsecurity"]
            for row in rows
        )
    ):
        raise RuntimeError(
            "RLS remediation requires all five tables to be migration-owned "
            "with RLS disabled"
        )

    policies = bind.execute(
        sa.text("""
            SELECT c.relname,p.polname
            FROM pg_catalog.pg_policy p
            JOIN pg_catalog.pg_class c ON c.oid=p.polrelid
            WHERE p.polrelid=ANY(CAST(:tables AS regclass[]))
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    if policies:
        raise RuntimeError("Unexpected pre-existing policies on RLS target tables")

    column_acls = bind.execute(
        sa.text("""
            SELECT c.relname,a.attname,COALESCE(r.rolname,'PUBLIC'),
                   acl.privilege_type,acl.is_grantable
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
            CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) acl
            LEFT JOIN pg_catalog.pg_roles r ON r.oid=acl.grantee
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
              AND a.attnum>0 AND NOT a.attisdropped AND a.attacl IS NOT NULL
            ORDER BY c.relname,a.attname,3,4
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    expected_column_acls = [
        ("users", "id", "vervfy_storage_lifecycle_owner", "SELECT", False)
    ]
    if [tuple(row) for row in column_acls] != expected_column_acls:
        raise RuntimeError("Unexpected column-level privileges on RLS target tables")

    allowed_grantees = {
        "PUBLIC",
        "postgres",
        "app_runtime",
        bind.exec_driver_sql("SELECT current_user").scalar_one(),
        *EXPOSED_ROLES,
    }
    grantees = bind.execute(
        sa.text("""
            SELECT DISTINCT COALESCE(r.rolname,'PUBLIC')
            FROM pg_catalog.pg_class c
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(c.relacl,pg_catalog.acldefault('r'::"char",c.relowner))
            ) acl
            LEFT JOIN pg_catalog.pg_roles r ON r.oid=acl.grantee
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
              AND acl.grantee<>c.relowner
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).scalars().all()
    if set(grantees) - allowed_grantees:
        raise RuntimeError("Unexpected direct grants on RLS target tables")

    required_roles = (
        bind.exec_driver_sql("SELECT current_user").scalar_one(),
        "app_runtime",
        "vervfy_storage_lifecycle_owner",
        *EXPOSED_ROLES,
        "postgres",
    )
    existing_roles = set(
        bind.execute(
            sa.text("SELECT rolname FROM pg_catalog.pg_roles WHERE rolname=ANY(:roles)"),
            {"roles": list(required_roles)},
        ).scalars()
    )
    if existing_roles != set(required_roles):
        raise RuntimeError("Required production table roles are missing")


def _revoke_public_access(bind):
    quoted_tables = ", ".join(f"public.{_quote(bind, table)}" for table in TABLES)
    grantees = ", ".join(
        ("PUBLIC", *(_quote(bind, role) for role in EXPOSED_ROLES))
    )
    op.execute(f"REVOKE ALL ON TABLE {quoted_tables} FROM {grantees}")
    op.execute(
        "REVOKE ALL ON TABLE public.alembic_version, public.artist_images, "
        "public.track_cover_cache FROM app_runtime"
    )
    op.execute(
        "REVOKE ALL ON TABLE public.users, public.auth_sessions FROM app_runtime"
    )
    op.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON TABLE public.users TO app_runtime")
    op.execute(
        "GRANT SELECT,INSERT,DELETE ON TABLE public.auth_sessions TO app_runtime"
    )


def _create_policies(bind):
    owner = _quote(bind, OWNER)
    migrator = _quote(
        bind, bind.exec_driver_sql("SELECT current_user").scalar_one()
    )
    for table in TABLES:
        qtable = f"public.{_quote(bind, table)}"
        op.execute(f"ALTER TABLE {qtable} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {qtable} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_migration_access ON {qtable} "
            f"FOR ALL TO {migrator} USING (true) WITH CHECK (true)"
        )
        if table != "alembic_version":
            op.execute(
                f"CREATE POLICY {table}_data_owner_access ON {qtable} "
                f"FOR ALL TO {owner} USING (true) WITH CHECK (true)"
            )

    op.execute("""
        CREATE POLICY users_tenant_access ON public.users
        FOR ALL TO app_runtime
        USING (id=current_setting('app.current_user_id',true))
        WITH CHECK (id=current_setting('app.current_user_id',true))
    """)
    op.execute("""
        CREATE POLICY users_storage_identity_access ON public.users
        FOR SELECT TO vervfy_storage_lifecycle_owner
        USING (true)
    """)
    op.execute("""
        CREATE POLICY auth_sessions_tenant_read ON public.auth_sessions
        FOR SELECT TO app_runtime
        USING (user_id=current_setting('app.current_user_id',true)
               AND id=current_setting('app.current_session_id',true))
    """)
    op.execute("""
        CREATE POLICY auth_sessions_tenant_insert ON public.auth_sessions
        FOR INSERT TO app_runtime
        WITH CHECK (user_id=current_setting('app.current_user_id',true))
    """)
    op.execute("""
        CREATE POLICY auth_sessions_tenant_delete ON public.auth_sessions
        FOR DELETE TO app_runtime
        USING (user_id=current_setting('app.current_user_id',true)
               OR id=current_setting('app.current_session_id',true))
    """)


def _create_secure_functions(bind):
    app_runtime = _quote(bind, "app_runtime")
    owner = _quote(bind, OWNER)
    exposed = ", ".join(_quote(bind, role) for role in EXPOSED_ROLES)
    op.execute("CREATE SCHEMA vervfy_rls")
    op.execute("REVOKE ALL ON SCHEMA vervfy_rls FROM PUBLIC")
    op.execute(f"REVOKE ALL ON SCHEMA vervfy_rls FROM {exposed}")
    op.execute(f"GRANT USAGE ON SCHEMA vervfy_rls TO {app_runtime}")
    op.execute(f"GRANT USAGE,CREATE ON SCHEMA vervfy_rls TO {owner}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {owner}")
    op.execute(
        "GRANT SELECT ON public.users, public.artist_images, "
        "public.track_cover_cache TO " + owner
    )
    op.execute(
        "GRANT INSERT,UPDATE ON public.artist_images, "
        "public.track_cover_cache TO " + owner
    )
    op.execute(f"SET LOCAL ROLE {owner}")

    function_sql = (
        """
        CREATE FUNCTION vervfy_rls.lookup_user_for_login(p_username text)
        RETURNS TABLE(id text,username text,password_hash text,session_version integer)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT u.id::text,u.username::text,u.password_hash::text,u.session_version
            FROM public.users AS u
            WHERE u.username_key=pg_catalog.lower(p_username)
            LIMIT 1
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.password_reset_account(p_email text)
        RETURNS TABLE(user_id text,email_verified boolean)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT u.id::text,u.email_verified
            FROM public.users AS u
            WHERE u.email IS NOT NULL
              AND u.password_hash IS NOT NULL
              AND pg_catalog.lower(u.email)=pg_catalog.lower(p_email)
            LIMIT 1
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.email_in_use(p_email text,p_excluding_user_id text)
        RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT EXISTS(
                SELECT 1 FROM public.users AS u
                WHERE u.email IS NOT NULL
                  AND pg_catalog.lower(u.email)=pg_catalog.lower(p_email)
                  AND (p_excluding_user_id IS NULL OR u.id<>p_excluding_user_id)
            )
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.count_users()
        RETURNS bigint
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT count(*) FROM public.users
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.list_user_ids()
        RETURNS TABLE(user_id text)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT u.id::text FROM public.users AS u ORDER BY u.id
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.artist_images_for_names(p_names text[])
        RETURNS TABLE(
            normalized_artist_name text,audiodb_id text,image_url text,
            banner_url text,status text,fetched_at timestamptz
        )
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF p_names IS NULL THEN
                RAISE EXCEPTION 'artist name batch is required'
                    USING ERRCODE='22004';
            END IF;
            IF cardinality(p_names)>500 THEN
                RAISE EXCEPTION 'artist name batch exceeds 500 entries'
                    USING ERRCODE='22023';
            END IF;
            RETURN QUERY
                SELECT c.normalized_artist_name::text,c.audiodb_id::text,c.image_url,
                       c.banner_url,c.status::text,c.fetched_at
                FROM public.artist_images AS c
                WHERE c.normalized_artist_name=ANY(p_names);
        END
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.save_artist_image(
            p_name text,p_audiodb_id text,p_image_url text,p_banner_url text,
            p_status text,p_fetched_at timestamptz
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            INSERT INTO public.artist_images(
                normalized_artist_name,audiodb_id,image_url,banner_url,status,fetched_at
            ) VALUES (
                p_name,p_audiodb_id,p_image_url,p_banner_url,p_status,p_fetched_at
            )
            ON CONFLICT(normalized_artist_name) DO UPDATE SET
                audiodb_id=EXCLUDED.audiodb_id,
                image_url=EXCLUDED.image_url,
                banner_url=EXCLUDED.banner_url,
                status=EXCLUDED.status,
                fetched_at=EXCLUDED.fetched_at;
        END
        $$
        """,
        """
        CREATE FUNCTION vervfy_rls.save_track_cover(
            p_key text,p_artist text,p_title text,p_album_id text,p_cover_url text,
            p_status text,p_fetched_at timestamptz
        ) RETURNS void
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            INSERT INTO public.track_cover_cache(
                cache_key,normalized_artist,normalized_title,audiodb_album_id,
                cover_url,status,fetched_at
            ) VALUES (
                p_key,p_artist,p_title,p_album_id,p_cover_url,p_status,p_fetched_at
            )
            ON CONFLICT(cache_key) DO UPDATE SET
                normalized_artist=EXCLUDED.normalized_artist,
                normalized_title=EXCLUDED.normalized_title,
                audiodb_album_id=EXCLUDED.audiodb_album_id,
                cover_url=EXCLUDED.cover_url,
                status=EXCLUDED.status,
                fetched_at=EXCLUDED.fetched_at;
        END
        $$
        """,
    )
    for statement in function_sql:
        op.execute(statement)

    signatures = (
        "vervfy_rls.lookup_user_for_login(text)",
        "vervfy_rls.password_reset_account(text)",
        "vervfy_rls.email_in_use(text,text)",
        "vervfy_rls.count_users()",
        "vervfy_rls.list_user_ids()",
        "vervfy_rls.artist_images_for_names(text[])",
        "vervfy_rls.save_artist_image(text,text,text,text,text,timestamptz)",
        "vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamptz)",
    )
    for signature in signatures:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC,{exposed}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {app_runtime}")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_rls FROM {owner}")
    op.execute("RESET ROLE")


def _verify_after(bind):
    rows = bind.execute(
        sa.text("""
            SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'SELECT') AS runtime_select,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'INSERT') AS runtime_insert,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'UPDATE') AS runtime_update,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'DELETE') AS runtime_delete
            FROM pg_catalog.pg_class c
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    states = {row.relname: tuple(row[1:]) for row in rows}
    expected_rls = (True, True)
    if len(states) != len(TABLES) or any(
        states[table][:2] != expected_rls for table in TABLES
    ):
        raise RuntimeError("RLS remediation postcondition failed")

    expected_runtime_privileges = {
        "users": (True, True, True, True),
        "artist_images": (False, False, False, False),
        "track_cover_cache": (False, False, False, False),
        "auth_sessions": (True, True, False, True),
        "alembic_version": (False, False, False, False),
    }
    if any(
        states[table][2:] != expected
        for table, expected in expected_runtime_privileges.items()
    ):
        raise RuntimeError("RLS remediation app_runtime grants are incorrect")

    for role in EXPOSED_ROLES:
        access = bind.execute(
            sa.text("""
                SELECT bool_or(pg_catalog.has_table_privilege(
                    :role,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                ))
                FROM pg_catalog.pg_class c
                WHERE c.oid=ANY(CAST(:tables AS regclass[]))
            """),
            {"role": role, "tables": [f"public.{table}" for table in TABLES]},
        ).scalar_one()
        if access:
            raise RuntimeError("An exposed Data API role retains table access")

    function_rows = bind.execute(
        sa.text("""
            SELECT p.oid::regprocedure::text AS signature,
                   pg_catalog.pg_get_userbyid(p.proowner) AS owner,
                   p.prosecdef,
                   p.proconfig,
                   pg_catalog.has_function_privilege('app_runtime',p.oid,'EXECUTE')
                       AS runtime_execute,
                   pg_catalog.has_function_privilege('anon',p.oid,'EXECUTE')
                       AS anon_execute,
                   pg_catalog.has_function_privilege('authenticated',p.oid,'EXECUTE')
                       AS authenticated_execute,
                   pg_catalog.has_function_privilege('service_role',p.oid,'EXECUTE')
                       AS service_execute,
                   EXISTS(
                       SELECT 1 FROM pg_catalog.aclexplode(
                           COALESCE(p.proacl,pg_catalog.acldefault('f'::"char",p.proowner))
                       ) acl WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE'
                   ) AS public_execute
            FROM pg_catalog.pg_proc p
            WHERE p.pronamespace='vervfy_rls'::regnamespace
        """)
    ).all()
    if len(function_rows) != 8 or any(
        row.owner != OWNER
        or not row.prosecdef
        or not any(
            setting.replace(" ", "") == "search_path=pg_catalog,pg_temp"
            for setting in (row.proconfig or [])
        )
        or not row.runtime_execute
        or any(row[index] for index in (5, 6, 7, 8))
        for row in function_rows
    ):
        raise RuntimeError("RLS remediation SECURITY DEFINER function ACLs are incorrect")

    schema_access = bind.execute(
        sa.text("""
            SELECT pg_catalog.has_schema_privilege('app_runtime','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('anon','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('authenticated','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('service_role','vervfy_rls','USAGE')
        """)
    ).one()
    if tuple(schema_access) != (True, False, False, False):
        raise RuntimeError("RLS remediation private schema ACLs are incorrect")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        raise RuntimeError("0046 requires the public application schema")
    identity = bind.execute(
        sa.text("""
            SELECT current_user,session_user,
                   r.rolsuper,r.rolbypassrls,r.rolcanlogin
            FROM pg_catalog.pg_roles r WHERE r.rolname=current_user
        """)
    ).one()
    if (
        identity.current_user != identity.session_user
        or identity.rolsuper
        or identity.rolbypassrls
        or not identity.rolcanlogin
    ):
        raise RuntimeError("0046 requires the restricted production migration login")
    _check_owner_role(bind)
    _check_tables(bind)
    _revoke_public_access(bind)
    _create_policies(bind)
    _create_secure_functions(bind)
    _verify_after(bind)


def downgrade():
    raise RuntimeError(
        "0046 is forward-only. Reversal requires a separately reviewed security "
        "migration and coordinated backend rollback."
    )
