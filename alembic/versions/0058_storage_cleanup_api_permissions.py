"""Verify the separately managed Supabase Storage cleanup permissions."""

import sqlalchemy as sa
from alembic import op

revision = "0058_storage_cleanup_api_permissions"
down_revision = "0057_b2_account_deletion_outbox"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
WORKER = "storage_cleanup_worker"
OWNER = "vervfy_storage_lifecycle_owner"
SUPABASE_MIGRATION_VERSION = "20261227190147"
SUPABASE_MIGRATION_NAME = "storage_cleanup_api_permissions"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0058 requires PostgreSQL")
    identity = bind.execute(
        sa.text("SELECT session_user,current_user")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR):
        raise RuntimeError(
            "0058 must run through the direct vervfy_prod_migrator login"
        )

    migration = bind.execute(sa.text("""
        SELECT name FROM supabase_migrations.schema_migrations
        WHERE version=:version
    """), {"version": SUPABASE_MIGRATION_VERSION}).scalar_one_or_none()
    if migration != SUPABASE_MIGRATION_NAME:
        raise RuntimeError(
            "The tracked Supabase Storage permissions migration must be applied first"
        )

    roles = bind.execute(sa.text("""
        SELECT
          (SELECT NOT rolsuper AND NOT rolbypassrls
             FROM pg_catalog.pg_roles WHERE rolname=:worker) AS worker_restricted,
          (SELECT NOT rolsuper AND NOT rolbypassrls AND NOT rolcanlogin
             FROM pg_catalog.pg_roles WHERE rolname=:owner) AS owner_restricted,
          pg_catalog.pg_has_role('authenticator',:worker,'SET') AS authenticator_can_assume,
          pg_catalog.has_schema_privilege(:worker,'storage','USAGE') AS worker_storage_usage,
          pg_catalog.has_schema_privilege(:owner,'storage','USAGE') AS owner_storage_usage,\n          pg_catalog.has_schema_privilege(:worker,'public','USAGE') AS worker_public_usage,
          pg_catalog.has_table_privilege(:worker,'storage.objects','SELECT') AS worker_select,
          pg_catalog.has_table_privilege(:worker,'storage.objects','DELETE') AS worker_delete,
          pg_catalog.has_table_privilege(:worker,'storage.objects','INSERT') AS worker_insert,
          pg_catalog.has_table_privilege(:worker,'storage.objects','UPDATE') AS worker_update,
          pg_catalog.has_table_privilege(:worker,'storage.objects','TRUNCATE') AS worker_truncate,
          pg_catalog.has_table_privilege(:worker,'storage.buckets','SELECT') AS worker_bucket_select,
          pg_catalog.has_function_privilege(
            :worker,'public.vervfy_storage_cleanup_object_delete_allowed(text,text)','EXECUTE'
          ) AS worker_helper_execute,
          pg_catalog.has_function_privilege(
            :owner,'storage.allow_any_operation(text[])','EXECUTE'
          ) AS owner_operation_helper_execute
    """), {"worker": WORKER, "owner": OWNER}).mappings().one()
    if (
        not roles.worker_restricted
        or not roles.owner_restricted
        or not roles.authenticator_can_assume
        or not roles.worker_storage_usage
        or not roles.owner_storage_usage
        or not roles.worker_select
        or not roles.worker_delete
        or roles.worker_insert
        or roles.worker_update
        or roles.worker_truncate
        or roles.worker_bucket_select
        or not roles.worker_helper_execute
        or not roles.owner_operation_helper_execute
    ):
        raise RuntimeError(
            "Supabase Storage cleanup roles or grants are not least-privilege"
        )

    membership = bind.execute(sa.text("""
        SELECT m.admin_option,m.inherit_option,m.set_option
        FROM pg_catalog.pg_auth_members m
        JOIN pg_catalog.pg_roles parent ON parent.oid=m.roleid
        JOIN pg_catalog.pg_roles member ON member.oid=m.member
        WHERE parent.rolname=:worker AND member.rolname='authenticator'
    """), {"worker": WORKER}).one_or_none()
    if membership is None or tuple(membership) != (False, False, True):
        raise RuntimeError(
            "authenticator must have SET-only membership in storage_cleanup_worker"
        )

    table = bind.execute(sa.text("""
        SELECT relrowsecurity
        FROM pg_catalog.pg_class
        WHERE oid='storage.objects'::regclass
    """)).scalar_one_or_none()
    if table is not True:
        raise RuntimeError("Supabase Storage objects RLS is not enabled")

    helper = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner) AS owner,
               p.prosecdef,
               pg_catalog.pg_get_functiondef(p.oid) AS definition
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'public.vervfy_storage_cleanup_object_delete_allowed(text,text)'
        )
    """)).mappings().one_or_none()
    if (
        helper is None
        or helper.owner != OWNER
        or not helper.prosecdef
        or "storage_cleanup_worker" not in helper.definition
        or "statement_timestamp()" not in helper.definition
        or "claim_token" not in helper.definition
        or "lease_until" not in helper.definition
        or "31daf7cc-8563-411f-94c7-944d607d1ef1" not in helper.definition
    ):
        raise RuntimeError(
            "Storage cleanup authorization helper ownership or claim fencing is invalid"
        )

    policies = bind.execute(sa.text("""
        SELECT policyname,cmd,roles::text[] AS roles,qual
        FROM pg_catalog.pg_policies
        WHERE schemaname='storage' AND tablename='objects'
          AND policyname IN (
            'storage_cleanup_worker_select_managed',
            'storage_cleanup_worker_delete_managed'
          )
        ORDER BY policyname
    """)).mappings().all()
    by_name = {row.policyname: row for row in policies}
    select_policy = by_name.get("storage_cleanup_worker_select_managed")
    delete_policy = by_name.get("storage_cleanup_worker_delete_managed")
    if (
        len(policies) != 2
        or select_policy is None
        or select_policy.cmd != "SELECT"
        or "storage_cleanup_worker" not in select_policy.roles
        or "cleanup_object_delete_allowed" not in select_policy.qual
        or "allow_any_operation" not in select_policy.qual
        or "delete_many" not in select_policy.qual
        or "get_authenticated_info" not in select_policy.qual
        or delete_policy is None
        or delete_policy.cmd != "DELETE"
        or "storage_cleanup_worker" not in delete_policy.roles
        or "cleanup_object_delete_allowed" not in delete_policy.qual
        or "allow_only_operation" not in delete_policy.qual
        or "delete_many" not in delete_policy.qual
    ):
        raise RuntimeError(
            "Storage cleanup SELECT/DELETE policies are not narrowly operation-scoped"
        )

    gates = bind.execute(sa.text("""
        SELECT
          (SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton)
             AS storage_cleanup_enabled,
          (SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton)
             AS b2_deletion_enabled
    """)).one()
    if tuple(gates) != (False, False):
        raise RuntimeError("0058 must leave both physical deletion gates closed")


def downgrade():
    raise RuntimeError(
        "0058 is forward-only: revoke and recover physical cleanup permissions manually"
    )
