"""Private dormant B2 ledger; no runtime capabilities or routing are enabled."""

import sqlalchemy as sa

from alembic import op

revision = "0036_b2_disabled"
down_revision = "0035_storage_providers"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    # Separate private schema: existing namespaces, objects and capabilities stay intact.
    op.execute("CREATE SCHEMA vervfy_b2")
    op.execute("REVOKE ALL ON SCHEMA vervfy_b2 FROM PUBLIC")
    schema_roles = (
        bind.execute(
            sa.text("""SELECT DISTINCT r.rolname
        FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) a
        JOIN pg_roles r ON r.oid=a.grantee
        WHERE n.nspname='vervfy_b2' AND a.grantee<>n.nspowner""")
        )
        .scalars()
        .all()
    )
    for role in schema_roles:
        op.execute(
            "REVOKE ALL ON SCHEMA vervfy_b2 FROM "
            + bind.dialect.identifier_preparer.quote(role)
        )
    op.execute("""CREATE TABLE vervfy_b2.policy (
        id integer PRIMARY KEY CHECK(id=1),
        bucket text NOT NULL CHECK(bucket='vervfy-aiudio'),
        region text NOT NULL CHECK(region='us-east-005'),
        endpoint text NOT NULL CHECK(endpoint='https://s3.us-east-005.backblazeb2.com'),
        storage_limit bigint NOT NULL CHECK(storage_limit BETWEEN 1 AND 9000000000),
        tenant_limit bigint NOT NULL CHECK(tenant_limit BETWEEN 1 AND 157286400),
        daily_limit bigint NOT NULL CHECK(daily_limit BETWEEN 1 AND 250000000),
        monthly_limit bigint NOT NULL CHECK(monthly_limit BETWEEN 1 AND 1000000000),
        tenant_daily_limit bigint NOT NULL CHECK(tenant_daily_limit BETWEEN 1 AND 100000000),
        tenant_monthly_limit bigint NOT NULL CHECK(tenant_monthly_limit BETWEEN 1 AND 500000000)
    )""")
    op.execute(
        "INSERT INTO vervfy_b2.policy VALUES (1,'vervfy-aiudio','us-east-005','https://s3.us-east-005.backblazeb2.com',9000000000,157286400,250000000,1000000000,100000000,500000000)"
    )
    op.execute("""CREATE TABLE vervfy_b2.objects (
        id uuid PRIMARY KEY, owner text NOT NULL,
        size bigint NOT NULL CHECK(size BETWEEN 1 AND 67108864),
        digest text NOT NULL CHECK(digest ~ '^[a-f0-9]{64}$'),
        state text NOT NULL CHECK(state IN ('held','ready')),
        version text,
        content_type text NOT NULL CHECK(content_type IN ('audio/mpeg','audio/mp4','audio/flac','audio/ogg','audio/wav','audio/x-wav','audio/aac')),
        CHECK((state='held' AND version IS NULL) OR
              (state='ready' AND length(version) BETWEEN 1 AND 1024 AND version<>'null'))
    )""")
    op.execute("""CREATE TABLE vervfy_b2.egress (
        id uuid PRIMARY KEY, owner text NOT NULL,
        bytes bigint NOT NULL CHECK(bytes>0),
        charged_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")
    op.execute("CREATE INDEX b2_egress_time ON vervfy_b2.egress(charged_at)")
    # Scrub unsafe default grants, including roles not named in this repository.
    for table in ("policy", "objects", "egress"):
        name = "vervfy_b2." + table
        op.execute(f"REVOKE ALL ON {name} FROM PUBLIC")
        roles = bind.execute(
            sa.text("""SELECT DISTINCT r.rolname
            FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a
            JOIN pg_roles r ON r.oid=a.grantee
            WHERE c.oid=to_regclass(:name) AND a.grantee<>c.relowner"""),
            {"name": name},
        ).scalars()
        for role in list(roles):
            op.execute(
                f"REVOKE ALL ON {name} FROM "
                + bind.dialect.identifier_preparer.quote(role)
            )
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        owner = bind.execute(
            sa.text(
                "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:name)"
            ),
            {"name": name},
        ).scalar_one()
        quoted = bind.dialect.identifier_preparer.quote(owner)
        op.execute(
            f"CREATE POLICY isolated_owner ON {name} TO {quoted} USING(true) WITH CHECK(true)"
        )
    op.execute("""CREATE FUNCTION vervfy_b2.guard_retention() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF TG_OP IN ('DELETE','TRUNCATE') THEN
                RAISE EXCEPTION 'B2 physical deletion and refunds are blocked' USING ERRCODE='55000';
            END IF;
            IF TG_TABLE_NAME='egress' THEN
                RAISE EXCEPTION 'B2 bandwidth charges are immutable' USING ERRCODE='55000';
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id OR NEW.owner IS DISTINCT FROM OLD.owner
               OR NEW.size IS DISTINCT FROM OLD.size OR NEW.digest IS DISTINCT FROM OLD.digest
               OR NEW.content_type IS DISTINCT FROM OLD.content_type
               OR OLD.state<>'held' OR NEW.state<>'ready' OR OLD.version IS NOT NULL THEN
                RAISE EXCEPTION 'B2 object identity is immutable' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION vervfy_b2.guard_retention() FROM PUBLIC")
    function_roles = (
        bind.execute(
            sa.text("""SELECT DISTINCT r.rolname
        FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
        JOIN pg_roles r ON r.oid=a.grantee
        WHERE p.oid='vervfy_b2.guard_retention()'::regprocedure
          AND a.grantee<>p.proowner""")
        )
        .scalars()
        .all()
    )
    for role in function_roles:
        op.execute(
            "REVOKE ALL ON FUNCTION vervfy_b2.guard_retention() FROM "
            + bind.dialect.identifier_preparer.quote(role)
        )
    for table in ("objects", "egress"):
        op.execute(
            f"CREATE TRIGGER b2_retained_rows BEFORE UPDATE OR DELETE ON vervfy_b2.{table} FOR EACH ROW EXECUTE FUNCTION vervfy_b2.guard_retention()"
        )
        op.execute(
            f"CREATE TRIGGER b2_retained_table BEFORE TRUNCATE ON vervfy_b2.{table} FOR EACH STATEMENT EXECUTE FUNCTION vervfy_b2.guard_retention()"
        )
    # No runtime grants, deletion function, provider registration or enable flag.


def downgrade():
    raise RuntimeError("0036 is forward-only: retained charges must survive")
