"""Immutable provider identities and additive, atomic provider ceilings.

Existing namespaces, paths, reservations and cleanup obligations are untouched.
"""

import importlib.util
from pathlib import Path

import sqlalchemy as sa

from alembic import op

revision = "0035_storage_providers"
down_revision = "0034_storage_byte_reservations"
branch_labels = None
depends_on = None
OWNER = "vervfy_storage_lifecycle_owner"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0035 requires the public application schema")
    # Reuse the reviewed ACL scrubber, including unsafe default grants.
    spec = importlib.util.spec_from_file_location(
        "quota_migration", Path(__file__).with_name("0034_storage_byte_reservations.py")
    )
    previous = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(previous)
    clear = previous._clear_function_acl

    op.execute("""CREATE TABLE vervfy_storage.provider_quota_policy (
        provider_id text PRIMARY KEY CHECK(provider_id='supabase'),
        limit_bytes bigint NOT NULL CHECK(limit_bytes>0)
    )""")
    # FORCE RLS on the existing policy also applies to its table owner.
    op.execute(f"SET LOCAL ROLE {OWNER}")
    ceiling = bind.execute(
        sa.text("SELECT total_limit_bytes FROM vervfy_storage.quota_policy WHERE id=1")
    ).scalar_one()
    op.execute("RESET ROLE")
    bind.execute(
        sa.text(
            "INSERT INTO vervfy_storage.provider_quota_policy VALUES ('supabase',:ceiling)"
        ),
        {"ceiling": ceiling},
    )
    op.execute("REVOKE ALL ON vervfy_storage.provider_quota_policy FROM PUBLIC")
    roles = (
        bind.execute(
            sa.text("""
        SELECT DISTINCT r.rolname FROM pg_catalog.pg_class c
        CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
        JOIN pg_catalog.pg_roles r ON r.oid=a.grantee
        WHERE c.oid='vervfy_storage.provider_quota_policy'::regclass
          AND a.grantee<>c.relowner
    """)
        )
        .scalars()
        .all()
    )
    for role in roles:
        op.execute(
            "REVOKE ALL ON vervfy_storage.provider_quota_policy FROM "
            + bind.dialect.identifier_preparer.quote(role)
        )
    op.execute(
        "ALTER TABLE vervfy_storage.provider_quota_policy ENABLE ROW LEVEL SECURITY"
    )
    op.execute(
        "ALTER TABLE vervfy_storage.provider_quota_policy FORCE ROW LEVEL SECURITY"
    )
    op.execute(
        f"CREATE POLICY provider_quota_owner ON vervfy_storage.provider_quota_policy TO {OWNER} USING(true) WITH CHECK(true)"
    )
    op.execute(
        f"GRANT SELECT, UPDATE ON vervfy_storage.provider_quota_policy TO {OWNER}"
    )
    # Constant defaults label old rows without rewriting any object identity or
    # namespace binding. The existing namespace statement trigger stays installed.
    op.execute("""ALTER TABLE vervfy_storage.namespaces ADD COLUMN provider_id text
        NOT NULL DEFAULT 'supabase' REFERENCES vervfy_storage.provider_quota_policy(provider_id),
        ADD CONSTRAINT namespace_provider_identity UNIQUE(id,provider_id)""")
    op.execute("""ALTER TABLE vervfy_storage.objects ADD COLUMN provider_id text
        NOT NULL DEFAULT 'supabase' REFERENCES vervfy_storage.provider_quota_policy(provider_id),
        ADD CONSTRAINT object_namespace_provider FOREIGN KEY(namespace_id,provider_id)
            REFERENCES vervfy_storage.namespaces(id,provider_id)""")
    op.execute(
        "CREATE INDEX storage_objects_provider ON vervfy_storage.objects(provider_id)"
    )
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_storage TO {OWNER}")
    op.execute("""CREATE FUNCTION vervfy_storage.guard_object_provider() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF NEW.provider_id IS DISTINCT FROM OLD.provider_id THEN
                RAISE EXCEPTION 'Storage provider identity is immutable' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END $$""")
    clear("guard_object_provider()")
    op.execute("""CREATE TRIGGER storage_object_provider_immutable
        BEFORE UPDATE ON vervfy_storage.objects FOR EACH ROW
        EXECUTE FUNCTION vervfy_storage.guard_object_provider()""")
    op.execute(f"SET LOCAL ROLE {OWNER}")
    # Preserve 0034 admission logic as a private implementation. All existing
    # callers keep their signature and now acquire the provider ceiling as well.
    clear("reserve_sized_object(text,text,bigint,bigint)")
    op.execute("""ALTER FUNCTION vervfy_storage.reserve_sized_object(text,text,bigint,bigint)
        RENAME TO _reserve_sized_global""")
    op.execute("""CREATE FUNCTION vervfy_storage.reserve_provider_object(
        p_provider text,p_kind text,p_extension text,p_bytes bigint,p_limit bigint
    ) RETURNS TABLE(object_id uuid,object_path text,upload_token uuid)
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER
    SET search_path=pg_catalog,pg_temp AS $$
    DECLARE cap bigint; used numeric;
    BEGIN
        IF p_provider IS DISTINCT FROM 'supabase' THEN
            RAISE EXCEPTION 'Storage provider is disabled' USING ERRCODE='42501';
        END IF;
        IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Storage quota requires READ COMMITTED' USING ERRCODE='55000';
        END IF;
        -- Always lock provider before global policy; waiting admissions read a
        -- fresh snapshot. Every state remains charged, including failed uploads.
        SELECT limit_bytes INTO STRICT cap FROM vervfy_storage.provider_quota_policy
            WHERE provider_id=p_provider FOR UPDATE;
        IF NOT EXISTS(SELECT 1 FROM vervfy_storage.namespaces
                      WHERE id=1 AND provider_id=p_provider) THEN
            RAISE EXCEPTION 'Storage provider binding differs' USING ERRCODE='55000';
        END IF;
        IF EXISTS(SELECT 1 FROM vervfy_storage.objects
                  WHERE provider_id=p_provider AND reserved_bytes IS NULL) THEN
            RAISE EXCEPTION 'Storage inventory requires reconciliation' USING ERRCODE='55000';
        END IF;
        SELECT coalesce(sum(reserved_bytes),0) INTO used FROM vervfy_storage.objects
            WHERE provider_id=p_provider;
        IF p_bytes IS NULL OR p_bytes<=0 OR p_limit IS NULL OR p_limit<=0 THEN
            RAISE EXCEPTION 'Positive storage reservation required' USING ERRCODE='22023';
        END IF;
        IF used+p_bytes>cap THEN
            RAISE EXCEPTION 'Retained storage quota exceeded' USING ERRCODE='54000';
        END IF;
        RETURN QUERY SELECT * FROM vervfy_storage._reserve_sized_global(
            p_kind,p_extension,p_bytes,p_limit);
    END $$""")
    clear("reserve_provider_object(text,text,text,bigint,bigint)")
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_storage.reserve_provider_object(text,text,text,bigint,bigint) TO app_runtime"
    )
    op.execute("""CREATE FUNCTION vervfy_storage.reserve_sized_object(
        p_kind text,p_extension text,p_bytes bigint,p_limit bigint
    ) RETURNS TABLE(object_id uuid,object_path text,upload_token uuid)
    LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        SELECT * FROM vervfy_storage.reserve_provider_object(
            'supabase',p_kind,p_extension,p_bytes,p_limit)
    $$""")
    clear("reserve_sized_object(text,text,bigint,bigint)")
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_storage.reserve_sized_object(text,text,bigint,bigint) TO app_runtime"
    )
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_storage FROM {OWNER}")


def downgrade():
    raise RuntimeError(
        "0035 is forward-only: provider identities and charges must survive"
    )
