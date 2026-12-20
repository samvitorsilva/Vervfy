"""Shared PostgreSQL security checks for upload-job routines."""

from sqlalchemy import text


UPLOAD_JOB_WRITER_LOCK_ID = 0x5645525646554E43
UPLOAD_JOB_PROCESSING_SIGNATURES = (
    "vervfy_storage.get_claimed_upload_job(text,text,uuid,uuid,text)",
    "vervfy_storage.validate_upload_job_claim(text,text,uuid,uuid)",
    "vervfy_storage.complete_upload_job(text,text,uuid,uuid,text,uuid)",
    "vervfy_storage.set_upload_job_artwork_error(text,text,uuid,uuid,text,text)",
    "vervfy_storage.finish_upload_job_artwork(text,text,uuid,uuid,text,bytea)",
    "vervfy_storage.record_upload_job_failure(text,text,uuid,uuid,integer)",
)


def verify_upload_job_processing_acl(connection, *, worker_execute: bool) -> None:
    """Require exact direct and effective ACLs for all six processing routines."""
    rows = connection.execute(
        text("""
            SELECT signature::regprocedure::text AS signature,
                   pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                   function.prosecdef AS security_definer,
                   function.proconfig,
                   COALESCE(
                       array_agg(DISTINCT
                           COALESCE(grantee.rolname, 'PUBLIC') || ':' ||
                           acl.privilege_type || ':' ||
                           acl.is_grantable::text
                           ORDER BY
                           COALESCE(grantee.rolname, 'PUBLIC') || ':' ||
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
                                 role.oid, function.oid, 'EXECUTE'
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
                    pg_catalog.acldefault('f'::"char", function.proowner)
                )
            ) AS acl ON true
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            GROUP BY function.oid,wanted.signature
        """),
        {"signatures": list(UPLOAD_JOB_PROCESSING_SIGNATURES)},
    ).mappings().all()

    expected_direct = {"app_runtime:EXECUTE:false"}
    expected_roles = {"app_runtime", "vervfy_storage_lifecycle_owner"}
    if worker_execute:
        expected_direct.add("storage_cleanup_worker:EXECUTE:false")
        expected_roles.add("storage_cleanup_worker")

    if len(rows) != len(UPLOAD_JOB_PROCESSING_SIGNATURES) or any(
        row["owner"] != "vervfy_storage_lifecycle_owner"
        or not row["security_definer"]
        or tuple(row["proconfig"] or ()) != ("search_path=pg_catalog, pg_temp",)
        or set(row["direct_acl"]) != expected_direct
        or set(row["effective_roles"]) != expected_roles
        for row in rows
    ):
        raise RuntimeError(
            "Tenant-scoped upload processing function ACLs are not exact"
        )


def verify_upload_job_role_memberships(connection) -> None:
    """Reject unauthorized direct, inherited, or SET-only paths into runtime roles."""
    rows = connection.execute(
        text("""
            SELECT target.rolname AS target,
                   member.rolname AS member,
                   grantor.rolname AS grantor,
                   membership.admin_option,
                   membership.inherit_option,
                   membership.set_option
            FROM pg_catalog.pg_auth_members AS membership
            JOIN pg_catalog.pg_roles AS target ON target.oid=membership.roleid
            JOIN pg_catalog.pg_roles AS member ON member.oid=membership.member
            JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=membership.grantor
            WHERE target.rolname IN ('app_runtime','storage_cleanup_worker')
        """)
    ).mappings().all()

    # Supabase may retain this provider-managed, inert administrative edge.
    # It grants neither INHERIT nor SET capability.
    allowed = {
        (
            "app_runtime",
            "postgres",
            "supabase_admin",
            True,
            False,
            False,
        ),
        (
            "storage_cleanup_worker",
            "postgres",
            "supabase_admin",
            True,
            False,
            False,
        )
    }
    actual = {
        (
            row["target"],
            row["member"],
            row["grantor"],
            row["admin_option"],
            row["inherit_option"],
            row["set_option"],
        )
        for row in rows
    }
    if actual - allowed:
        raise RuntimeError("Unexpected incoming upload-job capability membership")

    paths = connection.execute(
        text("""
            SELECT target.rolname AS target, member.rolname AS member
            FROM pg_catalog.pg_roles AS target
            CROSS JOIN pg_catalog.pg_roles AS member
            WHERE target.rolname IN ('app_runtime','storage_cleanup_worker')
              AND member.oid<>target.oid
              AND NOT member.rolsuper
              AND (
                  pg_catalog.pg_has_role(member.oid,target.oid,'USAGE')
                  OR pg_catalog.pg_has_role(member.oid,target.oid,'SET')
              )
        """)
    ).mappings().all()
    if paths:
        raise RuntimeError("Role can inherit or SET ROLE to an upload-job capability")


def verify_upload_job_writer_gate(
    connection, *, maintenance_active: bool = False
) -> None:
    """Require the installed, least-privilege trigger and cooperative lock guard."""
    functions = connection.execute(
        text("""
            SELECT function.oid,
                   function.proname,
                   pg_catalog.pg_get_userbyid(function.proowner) AS owner,
                   function.prosecdef AS security_definer,
                   function.proconfig,
                   pg_catalog.pg_get_functiondef(function.oid) AS definition,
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
            FROM pg_catalog.pg_proc AS function
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid=function.pronamespace
            CROSS JOIN pg_catalog.pg_roles AS role
            LEFT JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    function.proacl,
                    pg_catalog.acldefault('f'::"char",function.proowner)
                )
            ) AS acl ON true
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
            WHERE namespace.nspname='vervfy_storage'
              AND function.proname IN (
                  'assert_upload_jobs_available',
                  'guard_upload_jobs_write',
                  'set_upload_jobs_maintenance'
              )
            GROUP BY function.oid
        """)
    ).mappings().all()
    by_name = {row["proname"]: row for row in functions}
    available = by_name.get("assert_upload_jobs_available")
    trigger_function = by_name.get("guard_upload_jobs_write")
    set_maintenance = by_name.get("set_upload_jobs_maintenance")
    if (
        len(functions) != 3
        or available is None
        or trigger_function is None
        or set_maintenance is None
        or any(
            row["owner"] != "vervfy_storage_lifecycle_owner"
            or not row["security_definer"]
            or tuple(row["proconfig"] or ())
            != ("search_path=pg_catalog, pg_temp",)
            for row in functions
        )
        or set(available["direct_acl"])
        != {
            "app_runtime:EXECUTE:false",
            "storage_cleanup_worker:EXECUTE:false",
        }
        or set(available["effective_roles"])
        != {
            "app_runtime",
            "storage_cleanup_worker",
            "vervfy_storage_lifecycle_owner",
        }
        or trigger_function["direct_acl"]
        or set(trigger_function["effective_roles"])
        != {"vervfy_storage_lifecycle_owner"}
        or set_maintenance["direct_acl"]
        or set(set_maintenance["effective_roles"])
        != {"vervfy_storage_lifecycle_owner"}
        or f"pg_try_advisory_xact_lock_shared({UPLOAD_JOB_WRITER_LOCK_ID}"
        not in "".join(available["definition"].split())
        or "assert_upload_jobs_available" not in trigger_function["definition"]
    ):
        raise RuntimeError("Upload-job maintenance guard function contract differs")

    trigger = connection.execute(
        text("""
            SELECT trigger.tgenabled,
                   trigger.tgtype,
                   trigger.tgisinternal,
                   trigger.tgfoid='vervfy_storage.guard_upload_jobs_write()'::regprocedure
            FROM pg_catalog.pg_trigger AS trigger
            WHERE trigger.tgrelid='public.upload_jobs'::regclass
              AND trigger.tgname='upload_jobs_maintenance_gate'
        """)
    ).one_or_none()
    if trigger is None or tuple(trigger) != ("O", 31, False, True):
        raise RuntimeError("Upload-job maintenance trigger is missing or unsafe")

    active = connection.execute(
        text("""
            SELECT relation.relowner='vervfy_storage_lifecycle_owner'::regrole,
                   (SELECT count(*) FROM
                       vervfy_storage.upload_jobs_maintenance_gate
                    WHERE singleton),
                   (SELECT active
                    FROM vervfy_storage.upload_jobs_maintenance_gate
                    WHERE singleton)
            FROM pg_catalog.pg_class AS relation
            WHERE relation.oid=
                'vervfy_storage.upload_jobs_maintenance_gate'::regclass
        """)
    ).one_or_none()
    if active is None or tuple(active) != (
        True,
        1,
        maintenance_active,
    ):
        raise RuntimeError("Upload-job maintenance gate state is inconsistent")

    table_acl = connection.execute(
        text("""
            SELECT COALESCE(role.rolname,'PUBLIC') AS grantee,
                   acl.privilege_type,
                   acl.is_grantable
            FROM pg_catalog.pg_class AS relation
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    relation.relacl,
                    pg_catalog.acldefault('r'::"char",relation.relowner)
                )
            ) AS acl
            LEFT JOIN pg_catalog.pg_roles AS role ON role.oid=acl.grantee
            WHERE relation.oid=
                'vervfy_storage.upload_jobs_maintenance_gate'::regclass
              AND acl.grantee IS DISTINCT FROM relation.relowner
        """)
    ).all()
    if table_acl:
        raise RuntimeError("Upload-job maintenance gate table has unexpected grants")
