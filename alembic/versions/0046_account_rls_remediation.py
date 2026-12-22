"""Restrict account and shared-cache tables with role-scoped RLS."""

import hashlib
import re

import sqlalchemy as sa

from alembic import op
from supabase_role_memberships import assert_member_memberships, assert_role_memberships

revision = "0046_account_rls_remediation"
down_revision = "0045_recording_upload_recovery"
branch_labels = None
depends_on = None

OWNER = "vervfy_rls_data_owner"
LIFECYCLE_OWNER = "vervfy_storage_lifecycle_owner"
MIGRATOR_ROLE = "vervfy_prod_migrator"
EXPECTED_FUNCTION_BODY_SHA256 = {
    "vervfy_rls.lookup_user_for_login(text)": "849f868c20efc0e69d75c159347088f4a3d771ad926bf6ac959a329334b7efd5",
    "vervfy_rls.password_reset_account(text)": "9b12a2e83b47a13c08908a9536607f5221c5cbcc6f0c4416f0713ab8f13618bd",
    "vervfy_rls.email_in_use(text,text)": "9358abd14210910bfb7d293f0c81afcb2a4c4ba5ba210302ae574ef4669cfc73",
    "vervfy_rls.count_users()": "f398beb3c7979f93084e7dda791167832508f925cbdfefb9380472155bb92bec",
    "vervfy_rls.artist_images_for_names(text[])": "3f9dbd41867d8c32ace3c76fc0c3969a85fa5f9e3962f833d83ba2a4bd8b10c0",
    "vervfy_rls.save_artist_image(text,text,text,text,text,timestamp with time zone)": "7b38b146c87bcc502a89fa0009bf5287d67fcc094d602493a4904c3163fe9d81",
    "vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamp with time zone)": "bbf401557efe109bfead362a13d533673f0abf0f2e2c5c8c3d462ef64a25dde4",
}
APPROVED_SUPERUSERS = ("supabase_admin",)
EXPOSED_ROLES = ("anon", "authenticated", "service_role")
APPROVED_PROVIDER_READ_ALL_ROLES = (
    "supabase_etl_admin",
    "supabase_read_only_user",
)
APPLICATION_FACING_ROLES = (
    "app_runtime",
    *EXPOSED_ROLES,
)
PUBLIC_SCHEMA_NO_CREATE_ROLES = (
    *APPLICATION_FACING_ROLES,
    "google_auth_lookup",
    "vervfy_identity_lookup_owner",
    "vervfy_identity_lookup",
    OWNER,
    "vervfy_storage_lifecycle_owner",
    "vervfy_storage_cleanup",
    "storage_cleanup_worker",
)
TABLES = (
    "users",
    "artist_images",
    "track_cover_cache",
    "auth_sessions",
    "alembic_version",
)


def _quote(bind, identifier):
    return bind.dialect.identifier_preparer.quote(identifier)


def _check_migration_ddl_authority(bind):
    authority = bind.execute(
        sa.text("""
            SELECT pg_catalog.has_database_privilege(
                       current_user,current_database(),'CREATE'
                   ) AS can_create_schema,
                   pg_catalog.has_schema_privilege(
                       current_user,'public','USAGE'
                   ) AS can_use_public
        """)
    ).one()
    if tuple(authority) != (True, True):
        raise RuntimeError(
            "Migration login requires database CREATE and public schema USAGE"
        )


def _check_private_schema_absent(bind):
    exists = bind.execute(
        sa.text("""
            SELECT EXISTS(
                SELECT 1 FROM pg_catalog.pg_namespace
                WHERE nspname='vervfy_rls'
            )
        """)
    ).scalar_one()
    if exists:
        raise RuntimeError("Schema vervfy_rls already exists before migration 0046")


def _check_owner_function_defaults(bind):
    defaults = bind.execute(
        sa.text("""
            SELECT COALESCE(grantee.rolname,'PUBLIC') AS grantee,
                   acl.privilege_type,acl.is_grantable
            FROM pg_catalog.pg_default_acl AS d
            CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) AS acl
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            WHERE d.defaclrole=CAST(:owner AS regrole)
              AND d.defaclobjtype='f'
            ORDER BY grantee,acl.privilege_type
        """),
        {"owner": OWNER},
    ).all()
    if defaults:
        raise RuntimeError(
            f"Unexpected function default privileges for {OWNER}: "
            + ", ".join(
                f"{row.grantee} {row.privilege_type}"
                + (" WITH GRANT OPTION" if row.is_grantable else "")
                for row in defaults
            )
        )


def _check_exposed_role_table_defaults(bind):
    """Reject table defaults applied to objects created by the migration login.

    PostgreSQL applies a role's default ACLs only when that role creates the
    object. Provider-owned defaults are not inherited by objects created as
    current_user; functions created under OWNER are checked separately.
    """
    defaults = bind.execute(
        sa.text("""
            SELECT pg_catalog.pg_get_userbyid(d.defaclrole) AS owner,
                   COALESCE(n.nspname,'<global>') AS schema_name,
                   CASE WHEN acl.grantee=0 THEN 'PUBLIC'
                        ELSE COALESCE(grantee.rolname,'<missing role>') END AS grantee,
                   COALESCE(grantor.rolname,'<missing grantor>') AS grantor,
                   acl.privilege_type,acl.is_grantable AS grant_option,
                   exposed.role_name AS exposed_role
            FROM pg_catalog.pg_default_acl AS d
            LEFT JOIN pg_catalog.pg_namespace AS n ON n.oid=d.defaclnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) AS acl
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
            CROSS JOIN LATERAL (
                VALUES ('anon'),('authenticated'),('service_role')
            ) AS exposed(role_name)
            WHERE d.defaclobjtype='r'
              AND d.defaclrole=current_user::regrole
              AND (
                  d.defaclnamespace=0
                  OR n.nspname IN ('public','storage','graphql','graphql_public')
              )
              AND CASE
                  WHEN acl.grantee=0 THEN TRUE
                  ELSE acl.grantee=exposed.role_name::regrole
                    OR pg_catalog.pg_has_role(
                        exposed.role_name,acl.grantee,'USAGE'
                    )
                    OR pg_catalog.pg_has_role(
                        exposed.role_name,acl.grantee,'SET'
                    )
              END
            ORDER BY owner,schema_name,exposed_role,grantee,grantor,acl.privilege_type
        """)
    ).mappings().all()
    if defaults:
        raise RuntimeError(
            "Unexpected table default privileges reachable by exposed roles "
            "(anon, authenticated, service_role): "
            + "; ".join(
                f"owner={row.owner}, schema={row.schema_name}, grantee={row.grantee}, "
                f"grantor={row.grantor}, privilege={row.privilege_type}, "
                f"grant_option={row.grant_option}, exposed_role={row.exposed_role}"
                for row in defaults
            )
        )


def _check_service_role_table_defaults(bind):
    """Backward-compatible name for the exposed-role default ACL check."""
    _check_exposed_role_table_defaults(bind)


def _check_approved_provider_read_all_memberships(bind):
    mismatches = bind.execute(
        sa.text("""
            WITH approved AS (
                SELECT role_name
                FROM (VALUES ('supabase_etl_admin'),('supabase_read_only_user'))
                     AS roles(role_name)
            ),
            actual AS (
                SELECT member.rolname AS member_role,
                       grantor.rolname AS grantor_role,
                       membership.admin_option,
                       membership.inherit_option,
                       membership.set_option
                FROM pg_catalog.pg_auth_members AS membership
                JOIN pg_catalog.pg_roles AS granted
                  ON granted.oid=membership.roleid
                JOIN pg_catalog.pg_roles AS member
                  ON member.oid=membership.member
                JOIN pg_catalog.pg_roles AS grantor
                  ON grantor.oid=membership.grantor
                WHERE granted.rolname='pg_read_all_data'
                  AND member.rolname IN (
                      'supabase_etl_admin','supabase_read_only_user'
                  )
            )
            SELECT approved.role_name
            FROM approved
            LEFT JOIN actual ON actual.member_role=approved.role_name
            WHERE actual.member_role IS NULL
               OR actual.grantor_role<> 'supabase_admin'
               OR actual.admin_option
               OR NOT actual.inherit_option
               OR NOT actual.set_option
        """)
    ).scalars().all()
    if mismatches:
        raise RuntimeError(
            "Provider pg_read_all_data membership graph differs from the "
            "approved configuration: " + ", ".join(sorted(set(mismatches)))
        )

    application_access = bind.execute(
        sa.text("""
            SELECT role.rolname
            FROM pg_catalog.pg_roles AS role
            CROSS JOIN LATERAL (
                VALUES
                    ('app_runtime'),
                    ('anon'),
                    ('authenticated'),
                    ('service_role'),
                    ('google_auth_lookup'),
                    ('vervfy_identity_lookup_owner'),
                    ('vervfy_identity_lookup'),
                    ('vervfy_rls_data_owner'),
                    ('vervfy_storage_lifecycle_owner'),
                    ('vervfy_storage_cleanup'),
                    ('storage_cleanup_worker')
            ) AS app(role_name)
            WHERE role.rolname=app.role_name
              AND (
                  pg_catalog.pg_has_role(
                      role.oid,'pg_read_all_data'::regrole,'USAGE'
                  )
                  OR pg_catalog.pg_has_role(
                      role.oid,'pg_read_all_data'::regrole,'SET'
                  )
                  OR pg_catalog.pg_has_role(
                      role.oid,'supabase_etl_admin'::regrole,'USAGE'
                  )
                  OR pg_catalog.pg_has_role(
                      role.oid,'supabase_etl_admin'::regrole,'SET'
                  )
                  OR pg_catalog.pg_has_role(
                      role.oid,'supabase_read_only_user'::regrole,'USAGE'
                  )
                  OR pg_catalog.pg_has_role(
                      role.oid,'supabase_read_only_user'::regrole,'SET'
                  )
              )
            ORDER BY role.rolname
        """)
    ).scalars().all()
    if application_access:
        raise RuntimeError(
            "Application-facing roles can inherit or assume provider read "
            "privileges: " + ", ".join(application_access)
        )


def _check_private_schema_role_access(bind):
    _check_approved_provider_read_all_memberships(bind)
    unexpected_roles = bind.execute(
        sa.text("""
            WITH private_schema AS (
                SELECT oid,nspowner
                FROM pg_catalog.pg_namespace
                WHERE nspname='vervfy_rls'
            ),
            checked_roles AS (
                SELECT oid
                FROM pg_catalog.pg_roles
                WHERE NOT rolsuper
                  AND oid NOT IN (
                      current_user::regrole,
                      'app_runtime'::regrole,
                      CAST(:owner AS regrole)
                  )
                  AND NOT (
                      current_user::text=:migration_role
                      AND rolname='postgres'
                  )
                  -- These exact provider memberships are validated separately
                  -- above. They are internal operational roles, not
                  -- application-facing principals, and must not inherit or
                  -- assume private-schema access through an application role.
                  AND rolname NOT IN (
                      'supabase_etl_admin','supabase_read_only_user'
                  )
                  -- These predefined roles report implicit schema USAGE even
                  -- without an ACL or a member. Their actual member paths are
                  -- checked below, so the roles alone are not access paths.
                  AND rolname NOT IN ('pg_read_all_data','pg_write_all_data')
            ),
            access_holders AS (
                SELECT roles.oid
                FROM pg_catalog.pg_roles AS roles
                CROSS JOIN private_schema AS schema
                WHERE roles.rolsuper
                   OR roles.oid=schema.nspowner
                   OR pg_catalog.has_schema_privilege(roles.oid,schema.oid,'USAGE')
                   OR pg_catalog.has_schema_privilege(roles.oid,schema.oid,'CREATE')
            ),
            unexpected_effective_access AS (
                SELECT roles.rolname
                FROM checked_roles AS checked
                JOIN pg_catalog.pg_roles AS roles ON roles.oid=checked.oid
                CROSS JOIN private_schema AS schema
                WHERE pg_catalog.has_schema_privilege(
                          roles.oid,schema.oid,'USAGE'
                      )
                   OR pg_catalog.has_schema_privilege(
                          roles.oid,schema.oid,'CREATE'
                      )
                   OR pg_catalog.pg_has_role(
                          roles.oid,current_user::regrole,'SET'
                      )
            ),
            unexpected_set_access AS (
                SELECT checked_roles.oid
                FROM checked_roles
                CROSS JOIN access_holders
                WHERE checked_roles.oid<>access_holders.oid
                  AND pg_catalog.pg_has_role(
                      checked_roles.oid,access_holders.oid,'SET'
                  )
            )
            SELECT rolname FROM unexpected_effective_access
            UNION
            SELECT roles.rolname
            FROM unexpected_set_access AS unexpected
            JOIN pg_catalog.pg_roles AS roles ON roles.oid=unexpected.oid
        """),
        {"owner": OWNER, "migration_role": MIGRATOR_ROLE},
    ).scalars().all()
    if unexpected_roles:
        raise RuntimeError(
            "Unexpected roles can access schema vervfy_rls: "
            + ", ".join(sorted(unexpected_roles))
        )


def _check_runtime_role(bind):
    role = bind.execute(
        sa.text("""
            SELECT oid,rolcanlogin,rolinherit,rolsuper,rolbypassrls,rolcreatedb,
                   rolcreaterole,rolreplication
            FROM pg_catalog.pg_roles WHERE rolname='app_runtime'
        """)
    ).first()
    if role is None or tuple(role[1:]) != (
        True,
        True,
        False,
        False,
        False,
        False,
        False,
    ):
        raise RuntimeError(
            "Provision app_runtime as LOGIN INHERIT, NOSUPERUSER, NOBYPASSRLS, "
            "NOCREATEDB, NOCREATEROLE, NOREPLICATION"
        )

    assert_role_memberships(bind, "app_runtime", [])
    assert_member_memberships(bind, "app_runtime", [])


def _check_migration_role_memberships(bind):
    migration_role = bind.exec_driver_sql("SELECT current_user").scalar_one()
    expected_memberships = (
        [("postgres", "postgres", False, True, True)]
        if migration_role == MIGRATOR_ROLE
        else []
    )
    assert_role_memberships(bind, migration_role, expected_memberships)
    assert_member_memberships(
        bind,
        migration_role,
        [
            ("vervfy_identity_lookup_owner", "postgres", False, False, True),
            (OWNER, "postgres", False, False, True),
            (LIFECYCLE_OWNER, "postgres", False, False, True),
        ],
    )

    provider_owner_access = bind.execute(
        sa.text("""
            SELECT rolname
            FROM pg_catalog.pg_roles
            WHERE rolname IN ('postgres','supabase_admin')
              AND (
                  pg_catalog.pg_has_role(current_user,oid,'USAGE')
                  OR pg_catalog.pg_has_role(current_user,oid,'SET')
              )
            ORDER BY rolname
        """)
    ).scalars().all()
    if provider_owner_access:
        raise RuntimeError(
            "Migration login can inherit or SET ROLE to provider ACL owners: "
            + ", ".join(provider_owner_access)
        )

    unexpected_roles = bind.execute(
        sa.text("""
            SELECT roles.rolname
            FROM pg_catalog.pg_roles AS roles
            WHERE roles.oid<>current_user::regrole
              AND roles.rolname<>'postgres'
              AND NOT roles.rolsuper
              AND (
                  pg_catalog.pg_has_role(roles.oid,current_user::regrole,'USAGE')
                  OR pg_catalog.pg_has_role(roles.oid,current_user::regrole,'SET')
              )
            ORDER BY roles.rolname
        """)
    ).scalars().all()
    if unexpected_roles:
        raise RuntimeError(
            "Unexpected roles can inherit or SET ROLE to migration privileges: "
            + ", ".join(unexpected_roles)
        )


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
                   c.relkind,c.relrowsecurity,c.relforcerowsecurity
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
            or row["relkind"] not in ("r", "p")
            or row["relrowsecurity"]
            or row["relforcerowsecurity"]
            for row in rows
        )
    ):
        raise RuntimeError(
            "RLS remediation requires all five targets to be migration-owned "
            "ordinary or partitioned tables with RLS disabled"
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

    unexpected_owner_switch = bind.execute(
        sa.text("""
            SELECT roles.rolname
            FROM pg_catalog.pg_roles AS roles
            WHERE roles.oid<>current_user::regrole
              AND NOT roles.rolsuper
              AND roles.rolname<>ALL(CAST(:approved_switchers AS text[]))
              AND pg_catalog.pg_has_role(
                  roles.oid,current_user::regrole,'SET'
              )
            LIMIT 1
        """),
        {
            "approved_switchers": (
                ["postgres"] if current_user == MIGRATOR_ROLE else []
            )
        },
    ).first()
    if unexpected_owner_switch is not None:
        raise RuntimeError(
            "Unexpected role can SET ROLE to protected-table owner: "
            f"{unexpected_owner_switch.rolname}"
        )


def _check_lifecycle_owner_memberships(bind):
    role = bind.execute(
        sa.text("""
            SELECT rolcanlogin,rolinherit,rolsuper,rolbypassrls,rolcreatedb,
                   rolcreaterole,rolreplication
            FROM pg_catalog.pg_roles WHERE rolname=:role
        """),
        {"role": LIFECYCLE_OWNER},
    ).first()
    if role is None or tuple(role) != (
        False, False, False, False, False, False, False
    ):
        raise RuntimeError(
            f"Provision {LIFECYCLE_OWNER} as NOLOGIN, NOINHERIT, NOSUPERUSER, "
            "NOBYPASSRLS, NOCREATEDB, NOCREATEROLE, NOREPLICATION"
        )
    migration_role = bind.exec_driver_sql("SELECT current_user").scalar_one()
    assert_role_memberships(
        bind,
        LIFECYCLE_OWNER,
        [(migration_role, "postgres", False, False, True)],
    )
    assert_member_memberships(bind, LIFECYCLE_OWNER, [])


def _check_supabase_admin_role(bind):
    role = bind.execute(
        sa.text("""
            SELECT rolcanlogin,rolsuper
            FROM pg_catalog.pg_roles
            WHERE rolname='supabase_admin'
        """)
    ).first()
    if role is None or tuple(role) != (True, True):
        raise RuntimeError(
            "Provision supabase_admin as the expected LOGIN SUPERUSER "
            "control-plane role"
        )


def _check_superuser_catalog(bind):
    _check_supabase_admin_role(bind)
    unexpected_superusers = bind.execute(
        sa.text("""
            SELECT roles.rolname
            FROM pg_catalog.pg_roles AS roles
            WHERE roles.rolsuper
              AND roles.rolname::text<>ALL(CAST(:approved AS text[]))
            ORDER BY roles.rolname
        """),
        {"approved": list(APPROVED_SUPERUSERS)},
    ).scalars().all()
    if unexpected_superusers:
        raise RuntimeError(
            "Unexpected superuser roles: "
            + ", ".join(unexpected_superusers)
        )


def _check_public_schema_provisioning(bind):
    provisioning = bind.execute(
        sa.text("""
            SELECT database_owner.rolname AS database_owner,
                   schema_owner.rolname AS schema_owner,
                   pg_catalog.pg_has_role(
                       'postgres','pg_database_owner','SET'
                   ) AS postgres_can_set_database_owner,
                   pg_catalog.has_schema_privilege(
                       'postgres','public','CREATE'
                   ) AS postgres_can_create
            FROM pg_catalog.pg_database AS database
            JOIN pg_catalog.pg_roles AS database_owner
              ON database_owner.oid=database.datdba
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.nspname='public'
            JOIN pg_catalog.pg_roles AS schema_owner
              ON schema_owner.oid=namespace.nspowner
            WHERE database.datname=current_database()
        """)
    ).one()
    if tuple(provisioning) != ("postgres", "pg_database_owner", True, True):
        raise RuntimeError(
            "Supabase public schema must use the postgres-owned "
            "pg_database_owner provisioning model"
        )


def _check_public_schema_privileges(bind, *, require_owner_usage=False):
    _check_superuser_catalog(bind)
    _check_public_schema_provisioning(bind)

    required_usage = bind.execute(
        sa.text("""
            SELECT pg_catalog.has_schema_privilege('app_runtime','public','USAGE'),
                   pg_catalog.has_schema_privilege(:owner,'public','USAGE')
        """),
        {"owner": OWNER},
    ).one()
    if not required_usage[0] or (require_owner_usage and not required_usage[1]):
        raise RuntimeError("app_runtime and the data owner require public schema USAGE")

    public_create = bind.execute(
        sa.text("""
            SELECT EXISTS(
                SELECT 1
                FROM pg_catalog.pg_namespace AS n
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(
                        n.nspacl,
                        pg_catalog.acldefault('n'::"char", n.nspowner)
                    )
                ) AS acl
                WHERE n.nspname='public'
                  AND acl.grantee=0
                  AND acl.privilege_type='CREATE'
            )
        """)
    ).scalar_one()
    if public_create:
        raise RuntimeError("PUBLIC has CREATE on public schema")

    rows = bind.execute(
        sa.text("""
            SELECT expected.role_name,
                   roles.oid IS NOT NULL AS role_exists,
                   CASE
                       WHEN roles.oid IS NULL THEN FALSE
                       ELSE pg_catalog.has_schema_privilege(
                           roles.oid, 'public', 'CREATE'
                       )
                   END AS can_create
            FROM unnest(CAST(:roles AS text[])) AS expected(role_name)
            LEFT JOIN pg_catalog.pg_roles AS roles
                ON roles.rolname=expected.role_name
            ORDER BY expected.role_name
        """),
        {"roles": list(PUBLIC_SCHEMA_NO_CREATE_ROLES)},
    ).all()
    invalid_roles = [
        row.role_name
        for row in rows
        if not row.role_exists or row.can_create
    ]
    if invalid_roles:
        raise RuntimeError(
            "Missing roles or effective CREATE on public schema: "
            + ", ".join(invalid_roles)
        )

    exposed_superusers = bind.execute(
        sa.text("""
            SELECT rolname
            FROM pg_catalog.pg_roles
            WHERE rolname=ANY(:roles)
              AND rolsuper
            ORDER BY rolname
        """),
        {"roles": list(EXPOSED_ROLES)},
    ).scalars().all()
    if exposed_superusers:
        raise RuntimeError(
            "Exposed Data API roles must not be superusers: "
            + ", ".join(exposed_superusers)
        )

    unexpected_creators = bind.execute(
        sa.text("""
            SELECT roles.rolname
            FROM pg_catalog.pg_roles AS roles
            CROSS JOIN pg_catalog.pg_namespace AS namespace
            WHERE namespace.nspname='public'
              AND NOT roles.rolsuper
              AND roles.oid<>namespace.nspowner
              AND roles.oid<>current_user::regrole
              AND roles.rolname<>'postgres'
              AND pg_catalog.has_schema_privilege(
                  roles.oid, namespace.oid, 'CREATE'
              )
            ORDER BY roles.rolname
        """),
    ).scalars().all()
    if unexpected_creators:
        raise RuntimeError(
            "Unexpected roles have effective CREATE on public schema: "
            + ", ".join(unexpected_creators)
        )

    settable_creators = bind.execute(
        sa.text("""
            WITH checked_roles AS (
                SELECT roles.oid, roles.rolname
                FROM pg_catalog.pg_roles AS roles
                WHERE NOT roles.rolsuper
                  AND roles.oid<>current_user::regrole
            ),
            public_schema AS (
                SELECT oid, nspowner
                FROM pg_catalog.pg_namespace
                WHERE nspname='public'
            ),
            create_holders AS (
                SELECT roles.oid, roles.rolname
                FROM pg_catalog.pg_roles AS roles
                CROSS JOIN public_schema
                WHERE pg_catalog.has_schema_privilege(
                          roles.oid, public_schema.oid, 'CREATE'
                      )
                   OR roles.rolsuper
                   OR roles.oid=public_schema.nspowner
            )
            SELECT checked_roles.rolname AS checked_role,
                   create_holders.rolname AS role_with_create
            FROM checked_roles
            CROSS JOIN create_holders
            WHERE checked_roles.oid<>create_holders.oid
              AND pg_catalog.pg_has_role(
                  checked_roles.oid, create_holders.oid, 'SET'
              )
            ORDER BY checked_role, role_with_create
        """),
    ).all()
    actual_settable_paths = {
        (row.checked_role, row.role_with_create) for row in settable_creators
    }
    postgres_is_superuser = bind.execute(
        sa.text("""
            SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname='postgres'
        """)
    ).scalar_one()
    expected_settable_paths = set()
    if not postgres_is_superuser:
        expected_settable_paths.add(("postgres", "pg_database_owner"))
        if bind.exec_driver_sql("SELECT current_user").scalar_one() == MIGRATOR_ROLE:
            expected_settable_paths.add(("postgres", MIGRATOR_ROLE))
    if actual_settable_paths != expected_settable_paths:
        unexpected_paths = actual_settable_paths - expected_settable_paths
        missing_paths = expected_settable_paths - actual_settable_paths
        paths = [
            f"{role} -> {holder}"
            for role, holder in sorted(unexpected_paths | missing_paths)
        ]
        raise RuntimeError(
            "Unexpected or missing SET ROLE paths to public CREATE holders: "
            + ", ".join(paths)
        )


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
        "vervfy_rls.artist_images_for_names(text[])",
        "vervfy_rls.save_artist_image(text,text,text,text,text,timestamptz)",
        "vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamptz)",
    )
    for signature in signatures:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC,{exposed}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {app_runtime}")
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_rls FROM {owner}")


def _verify_after(bind):
    # Recheck the capability graphs after creating grants and policies so the
    # postflight cannot rely solely on preflight state.
    _check_runtime_role(bind)
    _check_migration_role_memberships(bind)
    _check_owner_role(bind)
    _check_lifecycle_owner_memberships(bind)

    rows = bind.execute(
        sa.text("""
            SELECT c.relname,pg_catalog.pg_get_userbyid(c.relowner) AS owner,
                   c.relrowsecurity,c.relforcerowsecurity,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'SELECT') AS runtime_select,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'INSERT') AS runtime_insert,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'UPDATE') AS runtime_update,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'DELETE') AS runtime_delete,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'TRUNCATE') AS runtime_truncate,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'REFERENCES') AS runtime_references,
                   pg_catalog.has_table_privilege('app_runtime',c.oid,'TRIGGER') AS runtime_trigger
            FROM pg_catalog.pg_class c
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    states = {row.relname: tuple(row[1:]) for row in rows}
    expected_rls = (True, True)
    current_user = bind.exec_driver_sql("SELECT current_user").scalar_one()
    if len(states) != len(TABLES) or any(
        states[table][0] != current_user or states[table][1:3] != expected_rls
        for table in TABLES
    ):
        raise RuntimeError("RLS remediation ownership or RLS postcondition failed")

    expected_runtime_privileges = {
        "users": (True, True, True, True, False, False, False),
        "artist_images": (False, False, False, False, False, False, False),
        "track_cover_cache": (False, False, False, False, False, False, False),
        "auth_sessions": (True, True, False, True, False, False, False),
        "alembic_version": (False, False, False, False, False, False, False),
    }
    if any(
        states[table][3:] != expected
        for table, expected in expected_runtime_privileges.items()
    ):
        raise RuntimeError("RLS remediation app_runtime grants are incorrect")

    expected_direct_table_acls = {
        (table, grantee, current_user, privilege, False)
        for table, grantee, privileges in (
            ("users", "app_runtime", ("SELECT", "INSERT", "UPDATE", "DELETE")),
            ("users", OWNER, ("SELECT",)),
            ("artist_images", OWNER, ("SELECT", "INSERT", "UPDATE")),
            ("track_cover_cache", OWNER, ("SELECT", "INSERT", "UPDATE")),
            ("auth_sessions", "app_runtime", ("SELECT", "INSERT", "DELETE")),
        )
        for privilege in privileges
    }
    direct_table_acls = bind.execute(
        sa.text("""
            SELECT c.relname,grantee.rolname,grantor.rolname,
                   acl.privilege_type,acl.is_grantable
            FROM pg_catalog.pg_class AS c
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(c.relacl,pg_catalog.acldefault('r'::\"char\",c.relowner))
            ) AS acl
            JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
              AND acl.grantee<>c.relowner
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    if (
        len(direct_table_acls) != len(expected_direct_table_acls)
        or {tuple(row) for row in direct_table_acls} != expected_direct_table_acls
    ):
        raise RuntimeError("RLS remediation direct table ACLs are not exact")

    expected_owner_privileges = {
        "users": (True, False, False, False, False, False, False),
        "artist_images": (True, True, True, False, False, False, False),
        "track_cover_cache": (True, True, True, False, False, False, False),
        "auth_sessions": (False, False, False, False, False, False, False),
        "alembic_version": (False, False, False, False, False, False, False),
    }
    for table, expected in expected_owner_privileges.items():
        privileges = bind.execute(
            sa.text("""
                SELECT pg_catalog.has_table_privilege(:owner,:table,'SELECT'),
                       pg_catalog.has_table_privilege(:owner,:table,'INSERT'),
                       pg_catalog.has_table_privilege(:owner,:table,'UPDATE'),
                       pg_catalog.has_table_privilege(:owner,:table,'DELETE'),
                       pg_catalog.has_table_privilege(:owner,:table,'TRUNCATE'),
                       pg_catalog.has_table_privilege(:owner,:table,'REFERENCES'),
                       pg_catalog.has_table_privilege(:owner,:table,'TRIGGER')
            """),
            {"owner": OWNER, "table": f"public.{table}"},
        ).one()
        if tuple(privileges) != expected:
            raise RuntimeError("RLS remediation data-owner table grants are incorrect")

    policies = bind.execute(
        sa.text("""
            SELECT c.relname AS table_name,p.polname,p.polcmd,p.polpermissive,
                   ARRAY(
                       SELECT roles.rolname
                       FROM unnest(p.polroles) AS assigned(role_oid)
                       JOIN pg_catalog.pg_roles AS roles ON roles.oid=assigned.role_oid
                       ORDER BY roles.rolname
                   ) AS role_names,
                   pg_catalog.pg_get_expr(p.polqual,p.polrelid) AS using_expression,
                   pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid) AS check_expression
            FROM pg_catalog.pg_policy AS p
            JOIN pg_catalog.pg_class AS c ON c.oid=p.polrelid
            WHERE p.polrelid=ANY(CAST(:tables AS regclass[]))
            ORDER BY c.relname,p.polname
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    expected_policies = {
        (table, f"{table}_migration_access", "*", (current_user,), "true", "true")
        for table in TABLES
    }
    expected_policies.update({
        (table, f"{table}_data_owner_access", "*", (OWNER,), "true", "true")
        for table in TABLES if table != "alembic_version"
    })
    expected_policies.update({
        ("users", "users_tenant_access", "*", ("app_runtime",),
         "((id)::text = current_setting('app.current_user_id'::text, true))",
         "((id)::text = current_setting('app.current_user_id'::text, true))"),
        ("users", "users_storage_identity_access", "r",
         ("vervfy_storage_lifecycle_owner",), "true", None),
        ("auth_sessions", "auth_sessions_tenant_read", "r", ("app_runtime",),
         "(((user_id)::text = current_setting('app.current_user_id'::text, true)) AND ((id)::text = current_setting('app.current_session_id'::text, true)))",
         None),
        ("auth_sessions", "auth_sessions_tenant_insert", "a", ("app_runtime",),
         None, "((user_id)::text = current_setting('app.current_user_id'::text, true))"),
        ("auth_sessions", "auth_sessions_tenant_delete", "d", ("app_runtime",),
         "(((user_id)::text = current_setting('app.current_user_id'::text, true)) OR ((id)::text = current_setting('app.current_session_id'::text, true)))",
         None),
    })
    actual_policies = {
        (
            row.table_name,
            row.polname,
            row.polcmd,
            tuple(row.role_names),
            row.using_expression,
            row.check_expression,
        )
        for row in policies
        if row.polpermissive
    }
    if len(policies) != len(expected_policies) or actual_policies != expected_policies:
        raise RuntimeError("RLS remediation policy definitions are incorrect")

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

    lifecycle_table_access = bind.execute(
        sa.text("""
            SELECT bool_or(pg_catalog.has_table_privilege(
                'vervfy_storage_lifecycle_owner',c.oid,
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
            ))
            FROM pg_catalog.pg_class AS c
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).scalar_one()
    if lifecycle_table_access:
        raise RuntimeError("Lifecycle role retains unexpected table-level access")

    public_access = bind.execute(
        sa.text("""
            SELECT EXISTS(
                SELECT 1
                FROM pg_catalog.pg_class AS c
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(c.relacl,pg_catalog.acldefault('r'::\"char\",c.relowner))
                ) AS acl
                WHERE c.oid=ANY(CAST(:tables AS regclass[]))
                  AND acl.grantee=0
            )
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).scalar_one()
    if public_access:
        raise RuntimeError("PUBLIC retains direct table access")

    column_acls = bind.execute(
        sa.text("""
            SELECT c.relname,a.attname,COALESCE(r.rolname,'PUBLIC'),
                   acl.privilege_type,acl.is_grantable
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_attribute AS a ON a.attrelid=c.oid
            CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) AS acl
            LEFT JOIN pg_catalog.pg_roles AS r ON r.oid=acl.grantee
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
        raise RuntimeError("RLS remediation column privileges are incorrect")

    unexpected_effective_column_privileges = bind.execute(
        sa.text("""
            SELECT c.relname,a.attname,privileges.privilege
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_attribute AS a ON a.attrelid=c.oid
            CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('REFERENCES'))
                AS privileges(privilege)
            WHERE c.oid=ANY(CAST(:tables AS regclass[]))
              AND a.attnum>0 AND NOT a.attisdropped
              AND pg_catalog.has_column_privilege(
                  'vervfy_storage_lifecycle_owner',c.oid,a.attnum,
                  privileges.privilege
              )
              AND NOT (
                  c.relname='users' AND a.attname='id'
                  AND privileges.privilege='SELECT'
              )
        """),
        {"tables": [f"public.{table}" for table in TABLES]},
    ).all()
    if unexpected_effective_column_privileges:
        raise RuntimeError(
            "RLS remediation lifecycle role has unexpected effective column privileges"
        )

    function_rows = bind.execute(
        sa.text("""
            SELECT p.oid,p.oid::regprocedure::text AS signature,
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
                   ) AS public_execute,
                   p.prosrc AS function_body,
                   pg_catalog.pg_get_function_result(p.oid) AS function_result,
                   p.proretset,
                   p.provolatile,
                   language.lanname AS language
            FROM pg_catalog.pg_proc p
            JOIN pg_catalog.pg_language AS language ON language.oid=p.prolang
            WHERE p.pronamespace='vervfy_rls'::regnamespace
        """)
    ).all()
    expected_function_signatures = (
        "vervfy_rls.lookup_user_for_login(text)",
        "vervfy_rls.password_reset_account(text)",
        "vervfy_rls.email_in_use(text,text)",
        "vervfy_rls.count_users()",
        "vervfy_rls.artist_images_for_names(text[])",
        "vervfy_rls.save_artist_image(text,text,text,text,text,timestamptz)",
        "vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamptz)",
    )
    expected_function_oids = bind.execute(
        sa.text("""
            SELECT pg_catalog.to_regprocedure(signature)::oid
            FROM unnest(CAST(:signatures AS text[])) AS expected(signature)
        """),
        {"signatures": list(expected_function_signatures)},
    ).scalars().all()
    if (
        len(function_rows) != len(expected_function_signatures)
        or len(expected_function_oids) != len(expected_function_signatures)
        or None in expected_function_oids
        or {row.oid for row in function_rows} != set(expected_function_oids)
    ):
        raise RuntimeError("RLS remediation SECURITY DEFINER function signatures are incorrect")

    unexpected_function_acls = bind.execute(
        sa.text("""
            SELECT p.oid
            FROM pg_catalog.pg_proc AS p
            WHERE p.pronamespace='vervfy_rls'::regnamespace
              AND (
                  (SELECT count(*)
                   FROM pg_catalog.aclexplode(
                       COALESCE(
                           p.proacl,
                           pg_catalog.acldefault('f'::\"char\",p.proowner)
                       )
                   )) <> 2
                  OR NOT EXISTS (
                      SELECT 1 FROM pg_catalog.aclexplode(
                          COALESCE(
                              p.proacl,
                              pg_catalog.acldefault('f'::\"char\",p.proowner)
                          )
                      ) AS acl
                      WHERE acl.grantee=p.proowner
                        AND acl.grantor=p.proowner
                        AND acl.privilege_type='EXECUTE'
                        AND NOT acl.is_grantable
                  )
                  OR NOT EXISTS (
                      SELECT 1 FROM pg_catalog.aclexplode(
                          COALESCE(
                              p.proacl,
                              pg_catalog.acldefault('f'::\"char\",p.proowner)
                          )
                      ) AS acl
                      WHERE acl.grantee='app_runtime'::regrole
                        AND acl.grantor=p.proowner
                        AND acl.privilege_type='EXECUTE'
                        AND NOT acl.is_grantable
                  )
                  OR EXISTS (
                      SELECT 1 FROM pg_catalog.aclexplode(
                          COALESCE(
                              p.proacl,
                              pg_catalog.acldefault('f'::\"char\",p.proowner)
                          )
                      ) AS acl
                      WHERE acl.grantee NOT IN (
                          p.proowner,'app_runtime'::regrole
                      )
                         OR acl.grantor<>p.proowner
                         OR acl.privilege_type<>'EXECUTE'
                         OR acl.is_grantable
                  )
              )
        """)
    ).scalars().all()
    if unexpected_function_acls:
        raise RuntimeError(
            "RLS remediation SECURITY DEFINER function ACLs are not exact"
        )

    if any(
            row.owner != OWNER
            or not row.prosecdef
            or [setting.replace(" ", "") for setting in (row.proconfig or [])]
            != ["search_path=pg_catalog,pg_temp"]
            or not row.runtime_execute
            or any(row[index] for index in (6, 7, 8, 9))
            for row in function_rows
    ):
        raise RuntimeError("RLS remediation SECURITY DEFINER function ACLs are incorrect")

    actual_function_bodies = {
        row.signature: hashlib.sha256(row.function_body.encode("utf-8")).hexdigest()
        for row in function_rows
    }
    if actual_function_bodies != EXPECTED_FUNCTION_BODY_SHA256:
        raise RuntimeError("RLS remediation SECURITY DEFINER function bodies are incorrect")

    expected_function_metadata = {
        "vervfy_rls.lookup_user_for_login(text)": (
            "TABLE(id text, username text, password_hash text, session_version integer)",
            True, "s", "sql",
        ),
        "vervfy_rls.password_reset_account(text)": (
            "TABLE(user_id text, email_verified boolean)", True, "s", "sql",
        ),
        "vervfy_rls.email_in_use(text,text)": ("boolean", False, "s", "sql"),
        "vervfy_rls.count_users()": ("bigint", False, "s", "sql"),
        "vervfy_rls.artist_images_for_names(text[])": (
            "TABLE(normalized_artist_name text, audiodb_id text, image_url text, banner_url text, status text, fetched_at timestamp with time zone)",
            True, "s", "plpgsql",
        ),
        "vervfy_rls.save_artist_image(text,text,text,text,text,timestamp with time zone)": (
            "void", False, "v", "plpgsql",
        ),
        "vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamp with time zone)": (
            "void", False, "v", "plpgsql",
        ),
    }
    actual_function_metadata = {
        row.signature: (
            re.sub(r"\s+", "", row.function_result),
            row.proretset,
            row.provolatile,
            row.language,
        )
        for row in function_rows
    }
    expected_function_metadata = {
        signature: (re.sub(r"\s+", "", result), *metadata)
        for signature, (result, *metadata) in expected_function_metadata.items()
    }
    if actual_function_metadata != expected_function_metadata:
        raise RuntimeError("RLS remediation SECURITY DEFINER function signatures are incorrect")

    schema_access = bind.execute(
        sa.text("""
            SELECT pg_catalog.has_schema_privilege('app_runtime','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('app_runtime','vervfy_rls','CREATE'),
                   pg_catalog.has_schema_privilege('anon','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('anon','vervfy_rls','CREATE'),
                   pg_catalog.has_schema_privilege('authenticated','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('authenticated','vervfy_rls','CREATE'),
                   pg_catalog.has_schema_privilege('service_role','vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege('service_role','vervfy_rls','CREATE'),
                   pg_catalog.has_schema_privilege(:owner,'vervfy_rls','USAGE'),
                   pg_catalog.has_schema_privilege(:owner,'vervfy_rls','CREATE')
        """),
        {"owner": OWNER},
    ).one()
    if tuple(schema_access) != (
        True,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
        True,
        False,
    ):
        raise RuntimeError(
            f"RLS remediation private schema ACLs are incorrect: {tuple(schema_access)}"
        )
    private_schema_issues = bind.execute(
        sa.text("""
            SELECT (
                SELECT n.nspowner=current_user::regrole
                FROM pg_catalog.pg_namespace AS n
                WHERE n.nspname='vervfy_rls'
            ) AS schema_owner_ok,
            EXISTS(
                SELECT 1
                FROM pg_catalog.pg_namespace AS n
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(n.nspacl,pg_catalog.acldefault('n'::\"char\",n.nspowner))
                ) AS acl
                WHERE n.nspname='vervfy_rls'
                  AND acl.grantee=0
            ) AS public_acl
        """),
        {"owner": OWNER},
    ).one()
    _check_private_schema_role_access(bind)
    if (
        private_schema_issues.schema_owner_ok is not True
        or private_schema_issues.public_acl
    ):
        raise RuntimeError("RLS remediation private schema ACLs are incorrect")

    private_schema_acls = bind.execute(
        sa.text("""
            SELECT grantee.rolname,grantor.rolname,acl.privilege_type,
                   acl.is_grantable
            FROM pg_catalog.pg_namespace AS n
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(n.nspacl,pg_catalog.acldefault('n'::\"char\",n.nspowner))
            ) AS acl
            JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
            WHERE n.nspname='vervfy_rls'
              AND acl.grantee<>n.nspowner
        """)
    ).all()
    expected_private_schema_acls = {
        ("app_runtime", current_user, "USAGE", False),
        (OWNER, current_user, "USAGE", False),
    }
    if (
        len(private_schema_acls) != len(expected_private_schema_acls)
        or {tuple(row) for row in private_schema_acls}
        != expected_private_schema_acls
    ):
        raise RuntimeError("RLS remediation private schema ACLs are not exact")
    _check_public_schema_privileges(bind, require_owner_usage=True)
    _check_exposed_role_table_defaults(bind)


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
    _check_migration_ddl_authority(bind)
    _check_runtime_role(bind)
    _check_migration_role_memberships(bind)
    _check_approved_provider_read_all_memberships(bind)
    _check_owner_role(bind)
    _check_tables(bind)
    _check_lifecycle_owner_memberships(bind)
    _check_private_schema_absent(bind)
    _check_owner_function_defaults(bind)
    _check_public_schema_privileges(bind, require_owner_usage=True)
    _check_exposed_role_table_defaults(bind)
    _revoke_public_access(bind)
    _create_policies(bind)
    _create_secure_functions(bind)
    _verify_after(bind)


def downgrade():
    raise RuntimeError(
        "0046 is forward-only. Reversal requires a separately reviewed security "
        "migration and coordinated backend rollback."
    )
