"""Create a closed-gate, transactional B2 account-deletion outbox.

No provider API is called by this migration or its triggers. Physical deletion
remains impossible until a separately reviewed worker and provider boundary exist.
"""

import sqlalchemy as sa
from alembic import op

revision = "0057_b2_account_deletion_outbox"
down_revision = "0056_managed_storage_cleanup_gate"
branch_labels = None
depends_on = None

OWNER = "vervfy_b2_deletion_owner"
WORKER = "b2_deletion_worker"
MIGRATOR = "vervfy_prod_migrator"
LIFECYCLE_OWNER = "vervfy_storage_lifecycle_owner"


def _verify_roles(bind):
    identity = bind.execute(sa.text(
        "SELECT session_user,current_user"
    )).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR):
        raise RuntimeError(
            "0057 must run through the direct vervfy_prod_migrator login"
        )
    ownership = bind.execute(sa.text("""
        SELECT
          (SELECT nspowner='vervfy_prod_migrator'::regrole
             FROM pg_catalog.pg_namespace WHERE nspname='vervfy_b2'),
          (SELECT count(*)=4 AND bool_and(
                    pg_catalog.pg_get_userbyid(c.relowner)='vervfy_prod_migrator'
                  )
             FROM pg_catalog.pg_class c
            WHERE c.oid IN (
              'public.users'::regclass,
              'vervfy_b2.objects'::regclass,
              'vervfy_b2.track_objects'::regclass,
              'vervfy_b2.artwork_objects'::regclass
            ))
    """)).one()
    if tuple(ownership) != (True, True):
        raise RuntimeError(
            "0057 migration login must own the public user table, B2 ledger "
            "tables, and B2 schema"
        )
    roles = bind.execute(sa.text("""
        SELECT rolname,rolcanlogin,rolsuper,rolbypassrls,rolcreatedb,
               rolcreaterole,rolreplication,rolinherit
        FROM pg_catalog.pg_roles
        WHERE rolname IN (:owner,:worker,:migrator)
    """), {"owner": OWNER, "worker": WORKER, "migrator": MIGRATOR}).all()
    by_name = {row.rolname: row for row in roles}
    owner = by_name.get(OWNER)
    worker = by_name.get(WORKER)
    migrator = by_name.get(MIGRATOR)
    if owner is None or tuple(owner[1:]) != (False,False,False,False,False,False,False):
        raise RuntimeError("0057 requires the restricted NOLOGIN B2 deletion owner role")
    if worker is None or tuple(worker[1:]) != (True,False,False,False,False,False,False):
        raise RuntimeError("0057 requires the restricted LOGIN B2 deletion worker role")
    if migrator is None or not migrator.rolcanlogin or any(migrator[i] for i in range(2,7)):
        raise RuntimeError("0057 requires the restricted production migration login")

    memberships = bind.execute(sa.text("""
        SELECT parent.rolname AS granted_role, member.rolname AS member_role,
               grantor.rolname AS grantor_role,
               m.admin_option,m.inherit_option,m.set_option
        FROM pg_catalog.pg_auth_members m
        JOIN pg_catalog.pg_roles parent ON parent.oid=m.roleid
        JOIN pg_catalog.pg_roles member ON member.oid=m.member
        JOIN pg_catalog.pg_roles grantor ON grantor.oid=m.grantor
        WHERE (parent.rolname IN (:owner,:worker)
           OR member.rolname IN (:owner,:worker))
          AND member.rolname <> 'postgres'
        ORDER BY parent.rolname,member.rolname
    """), {"owner": OWNER, "worker": WORKER}).all()
    # Supabase grants its platform-managed postgres role membership in new
    # roles with supabase_admin as grantor. That platform role is privileged
    # independently and is not an application/worker identity. Validate every
    # non-platform membership strictly; in particular, no app role may assume
    # either deletion role.
    expected = [(OWNER, MIGRATOR, False, False, True)]
    actual = [(r.granted_role,r.member_role,bool(r.admin_option),
               bool(r.inherit_option),bool(r.set_option)) for r in memberships]
    if actual != expected:
        raise RuntimeError("0057 B2 deletion roles have unexpected application membership grants")
    if not bind.execute(
        sa.text("SELECT pg_catalog.has_schema_privilege(:owner,'public','USAGE')"),
        {"owner": OWNER},
    ).scalar_one():
        raise RuntimeError(
            "0057 B2 deletion owner requires pre-provisioned USAGE on public schema"
        )
    if not bind.execute(
        sa.text("SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')"),
        {"owner": OWNER},
    ).scalar_one():
        raise RuntimeError("0057 migration login cannot SET ROLE to B2 deletion owner")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0057 requires PostgreSQL")
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0057 requires the public application schema")
    _verify_roles(bind)

    # The lifecycle owner's narrow CREATE/DELETE privileges are
    # pre-provisioned by a DBA. The migration login's schema USAGE and table
    # TRIGGER capabilities are verified against its existing ownership.
    # Fail before creating anything if any prerequisite is missing.
    lifecycle_prerequisites = bind.execute(sa.text("""
        SELECT
          pg_catalog.has_schema_privilege(:owner,'vervfy_storage','CREATE'),
          pg_catalog.has_table_privilege(
              :owner,'vervfy_storage.recording_claims','DELETE'
          ),
          pg_catalog.has_schema_privilege(current_user,'vervfy_storage','USAGE'),
          pg_catalog.has_table_privilege(
              current_user,'vervfy_storage.objects','TRIGGER'
          ),
          pg_catalog.pg_has_role(current_user,:owner,'SET')
    """), {"owner": LIFECYCLE_OWNER}).one()
    if tuple(lifecycle_prerequisites) != (True, True, True, True, True):
        raise RuntimeError(
            "0057 requires DBA-preprovisioned lifecycle CREATE/DELETE "
            "and persistent SET ROLE membership; migrator schema/table "
            "capabilities must follow existing ownership"
        )

    # The dedicated owner gets only the read surface needed to snapshot B2.
    op.execute(f"GRANT USAGE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"GRANT SELECT(owner,id,size,digest,state,version,content_type) ON vervfy_b2.objects TO {OWNER}")
    op.execute(f"GRANT SELECT(owner,track_id,object_id) ON vervfy_b2.track_objects TO {OWNER}")
    op.execute(f"GRANT SELECT(owner,track_id,object_id) ON vervfy_b2.artwork_objects TO {OWNER}")
    op.execute(f"GRANT SELECT(id) ON public.users TO {OWNER}")
    owner_write_access = bind.execute(sa.text("""
        SELECT
          has_table_privilege(:owner,'vervfy_b2.objects','INSERT')
          OR has_table_privilege(:owner,'vervfy_b2.objects','UPDATE')
          OR has_table_privilege(:owner,'vervfy_b2.objects','DELETE')
          OR has_table_privilege(:owner,'vervfy_b2.objects','TRUNCATE')
          OR has_table_privilege(:owner,'vervfy_b2.track_objects','INSERT')
          OR has_table_privilege(:owner,'vervfy_b2.track_objects','UPDATE')
          OR has_table_privilege(:owner,'vervfy_b2.track_objects','DELETE')
          OR has_table_privilege(:owner,'vervfy_b2.track_objects','TRUNCATE')
          OR has_table_privilege(:owner,'vervfy_b2.artwork_objects','INSERT')
          OR has_table_privilege(:owner,'vervfy_b2.artwork_objects','UPDATE')
          OR has_table_privilege(:owner,'vervfy_b2.artwork_objects','DELETE')
          OR has_table_privilege(:owner,'vervfy_b2.artwork_objects','TRUNCATE')
          OR has_table_privilege(:owner,'public.users','UPDATE')
    """), {"owner": OWNER}).scalar_one()
    if owner_write_access:
        raise RuntimeError(
            "0057 B2 deletion owner must remain read-only on immutable ledger and users"
        )
    worker_data_access = bind.execute(sa.text("""
        SELECT
          has_table_privilege(:worker,'vervfy_b2.objects','SELECT')
          OR has_table_privilege(:worker,'vervfy_b2.objects','INSERT')
          OR has_table_privilege(:worker,'vervfy_b2.objects','UPDATE')
          OR has_table_privilege(:worker,'vervfy_b2.objects','DELETE')
          OR has_table_privilege(:worker,'vervfy_b2.track_objects','SELECT')
          OR has_table_privilege(:worker,'vervfy_b2.track_objects','INSERT')
          OR has_table_privilege(:worker,'vervfy_b2.track_objects','UPDATE')
          OR has_table_privilege(:worker,'vervfy_b2.track_objects','DELETE')
          OR has_table_privilege(:worker,'vervfy_b2.artwork_objects','SELECT')
          OR has_table_privilege(:worker,'vervfy_b2.artwork_objects','INSERT')
          OR has_table_privilege(:worker,'vervfy_b2.artwork_objects','UPDATE')
          OR has_table_privilege(:worker,'vervfy_b2.artwork_objects','DELETE')
          OR has_table_privilege(:worker,'public.users','SELECT')
          OR has_table_privilege(:worker,'public.users','UPDATE')
    """), {"worker": WORKER}).scalar_one()
    if worker_data_access:
        raise RuntimeError(
            "0057 B2 deletion worker must not access account or immutable ledger tables"
        )
    # FORCE RLS on the B2 ledger means table grants alone are insufficient.
    # These narrowly scoped identity-only policies expose no application rows.
    op.execute(f"CREATE POLICY b2_deletion_owner_objects ON vervfy_b2.objects FOR SELECT TO {OWNER} USING(true)")
    op.execute(f"CREATE POLICY b2_deletion_owner_tracks ON vervfy_b2.track_objects FOR SELECT TO {OWNER} USING(true)")
    op.execute(f"CREATE POLICY b2_deletion_owner_artwork ON vervfy_b2.artwork_objects FOR SELECT TO {OWNER} USING(true)")
    op.execute(f"CREATE POLICY b2_deletion_owner_user_identity ON public.users FOR SELECT TO {OWNER} USING(true)")
    op.execute(f"GRANT CREATE ON SCHEMA vervfy_b2 TO {OWNER}")
    op.execute(f"SET LOCAL ROLE {OWNER}")

    op.execute("""
        CREATE TABLE vervfy_b2.account_deletion_gate (
            singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
            enabled boolean NOT NULL DEFAULT false
        )
    """)
    op.execute("INSERT INTO vervfy_b2.account_deletion_gate(singleton,enabled) VALUES(true,false)")
    op.execute("""
        CREATE FUNCTION vervfy_b2.set_account_deletion_enabled(p_enabled boolean)
        RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            IF session_user<>'vervfy_prod_migrator' OR p_enabled IS NULL THEN
                RAISE EXCEPTION 'B2 deletion activation requires the migration login'
                    USING ERRCODE='42501';
            END IF;
            UPDATE vervfy_b2.account_deletion_gate
               SET enabled=p_enabled WHERE singleton;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 account deletion gate is missing'
                    USING ERRCODE='55000';
            END IF;
            RETURN p_enabled;
        END
        $b2$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_b2.set_account_deletion_enabled(boolean) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.set_account_deletion_enabled(boolean) "
        "TO vervfy_prod_migrator"
    )
    op.execute("""
        CREATE TABLE vervfy_b2.account_deletion_requests (
            id uuid PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
            owner text NOT NULL UNIQUE,
            status text NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','processing','completed','held')),
            created_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE vervfy_b2.account_deletion_items (
            request_id uuid NOT NULL REFERENCES vervfy_b2.account_deletion_requests(id),
            object_id uuid NOT NULL,
            object_key text NOT NULL,
            provider_version_id text,
            size bigint NOT NULL CHECK(size BETWEEN 1 AND 67108864),
            digest text NOT NULL CHECK(digest ~ '^[a-f0-9]{64}$'),
            content_type text NOT NULL,
            source_state text NOT NULL CHECK(source_state IN ('held','ready')),
            status text NOT NULL CHECK(
                status IN ('pending','leased','deleting','verifying','retry','done','held')
            ),
            attempt_count smallint NOT NULL DEFAULT 0
                CHECK(attempt_count BETWEEN 0 AND 100),
            next_attempt_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            last_attempt_at timestamptz,
            lease_token uuid,
            lease_expires_at timestamptz,
            verified_absent_at timestamptz,
            failure_code text CHECK(failure_code IS NULL OR failure_code IN (
                'provider_timeout','provider_rejected','unexpected_version',
                'incomplete_listing','identity_mismatch','database_conflict',
                'lease_expired','manual_review'
            )),
            created_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
            PRIMARY KEY(request_id,object_id),
            UNIQUE(object_key,provider_version_id),
            CHECK(object_key ~ '^media/[0-9a-f-]{36}$'),
            CHECK(
                (source_state='held' AND provider_version_id IS NULL AND status='held')
                OR
                (source_state='ready' AND provider_version_id IS NOT NULL
                 AND length(provider_version_id) BETWEEN 1 AND 1024
                 AND provider_version_id<>'null'
                 AND status IN ('pending','leased','deleting','verifying','retry','done','held'))
            ),
            CHECK(
                (status IN ('leased','deleting','verifying')
                 AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
                OR
                (status NOT IN ('leased','deleting','verifying')
                 AND lease_token IS NULL AND lease_expires_at IS NULL)
            ),
            CHECK((status='done') = (verified_absent_at IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX account_deletion_items_ready "
        "ON vervfy_b2.account_deletion_items(status,next_attempt_at,created_at) "
        "WHERE status IN ('pending','retry')"
    )
    op.execute(
        "CREATE INDEX account_deletion_items_expired_lease "
        "ON vervfy_b2.account_deletion_items(lease_expires_at) "
        "WHERE status IN ('leased','deleting','verifying')"
    )
    for table in ("account_deletion_gate","account_deletion_requests","account_deletion_items"):
        op.execute(f"REVOKE ALL ON vervfy_b2.{table} FROM PUBLIC")
        op.execute(f"ALTER TABLE vervfy_b2.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE vervfy_b2.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY b2_deletion_owner ON vervfy_b2.{table} "
            f"TO {OWNER} USING(true) WITH CHECK(true)"
        )
        op.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON vervfy_b2.{table} TO {OWNER}")

    op.execute("""
        CREATE FUNCTION vervfy_b2.guard_account_owned_insert()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(NEW.owner, 94855734117977)
            );
            PERFORM 1 FROM public.users WHERE id=NEW.owner;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 account is unavailable' USING ERRCODE='42501';
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.enqueue_account_deletion()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE deletion_request_id uuid;
        BEGIN
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(OLD.id, 94855734117977)
            );
            IF NOT EXISTS(
                SELECT 1 FROM vervfy_b2.objects WHERE owner=OLD.id
            ) THEN
                RETURN OLD;
            END IF;

            IF EXISTS(
                SELECT 1 FROM vervfy_b2.track_objects t
                WHERE t.owner=OLD.id AND NOT EXISTS(
                    SELECT 1 FROM vervfy_b2.objects o
                    WHERE o.owner=t.owner AND o.id=t.object_id
                )
            ) OR EXISTS(
                SELECT 1 FROM vervfy_b2.artwork_objects a
                WHERE a.owner=OLD.id AND a.object_id IS NOT NULL
                  AND NOT EXISTS(
                    SELECT 1 FROM vervfy_b2.objects o
                    WHERE o.owner=a.owner AND o.id=a.object_id
                  )
            ) THEN
                RAISE EXCEPTION 'B2 account ledger references are inconsistent'
                    USING ERRCODE='55000';
            END IF;

            INSERT INTO vervfy_b2.account_deletion_requests(owner)
            VALUES(OLD.id)
            ON CONFLICT(owner) DO NOTHING
            RETURNING id INTO deletion_request_id;
            IF deletion_request_id IS NULL THEN
                SELECT id INTO STRICT deletion_request_id
                FROM vervfy_b2.account_deletion_requests WHERE owner=OLD.id;
            END IF;

            INSERT INTO vervfy_b2.account_deletion_items(
                request_id,object_id,object_key,provider_version_id,size,digest,
                content_type,source_state,status
            )
            SELECT deletion_request_id,o.id,'media/'||o.id::text,o.version,o.size,o.digest,
                   o.content_type,o.state,
                   CASE WHEN o.state='ready' THEN 'pending' ELSE 'held' END
            FROM vervfy_b2.objects o
            WHERE o.owner=OLD.id
            ON CONFLICT(request_id,object_id) DO NOTHING;

            PERFORM vervfy_b2.refresh_account_deletion_request(deletion_request_id);
            RETURN OLD;
        END
        $$
    """)

    op.execute("""
        CREATE FUNCTION vervfy_b2.refresh_account_deletion_request(p_request_id uuid)
        RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            UPDATE vervfy_b2.account_deletion_requests r
               SET status=CASE
                   WHEN EXISTS(
                       SELECT 1 FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id AND i.status='held'
                   ) THEN 'held'
                   WHEN NOT EXISTS(
                       SELECT 1 FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id AND i.status<>'done'
                   ) THEN 'completed'
                   WHEN EXISTS(
                       SELECT 1 FROM vervfy_b2.account_deletion_items i
                       WHERE i.request_id=p_request_id
                         AND i.status IN ('leased','deleting','verifying')
                   ) THEN 'processing'
                   ELSE 'pending'
               END,
               updated_at=pg_catalog.clock_timestamp()
             WHERE r.id=p_request_id;
        END
        $b2$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.claim_account_deletion_items(
            p_limit integer, p_lease_seconds integer
        ) RETURNS TABLE(
            request_id uuid, object_id uuid, object_key text,
            provider_version_id text, size bigint, digest text,
            content_type text, attempt_count smallint, lease_token uuid
        ) LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        DECLARE gate_enabled boolean;
        BEGIN
            IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50
               OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 900 THEN
                RAISE EXCEPTION 'Invalid B2 deletion lease request'
                    USING ERRCODE='22023';
            END IF;
            SELECT enabled INTO STRICT gate_enabled
              FROM vervfy_b2.account_deletion_gate WHERE singleton;
            IF NOT gate_enabled THEN
                RAISE EXCEPTION 'B2 account deletion is disabled'
                    USING ERRCODE='55000';
            END IF;

            UPDATE vervfy_b2.account_deletion_items i
               SET status='held', lease_token=NULL, lease_expires_at=NULL,
                   failure_code='manual_review',
                   updated_at=pg_catalog.clock_timestamp()
             WHERE i.attempt_count>=100
               AND (
                   i.status IN ('pending','retry')
                   OR (i.status IN ('leased','deleting','verifying')
                       AND i.lease_expires_at<=pg_catalog.clock_timestamp())
               );
            UPDATE vervfy_b2.account_deletion_requests r
               SET status='held', updated_at=pg_catalog.clock_timestamp()
             WHERE r.id IN (
                 SELECT DISTINCT i.request_id
                 FROM vervfy_b2.account_deletion_items i
                 WHERE i.status='held' AND i.failure_code='manual_review'
             );

            RETURN QUERY
            WITH candidates AS (
                SELECT i.request_id,i.object_id
                FROM vervfy_b2.account_deletion_items i
                WHERE i.source_state='ready'
                  AND i.attempt_count<100
                  AND (
                      (i.status IN ('pending','retry')
                       AND i.next_attempt_at<=pg_catalog.clock_timestamp())
                      OR
                      (i.status IN ('leased','deleting','verifying')
                       AND i.lease_expires_at<=pg_catalog.clock_timestamp())
                  )
                ORDER BY i.next_attempt_at,i.created_at
                LIMIT p_limit
                FOR UPDATE OF i SKIP LOCKED
            ),
            claimed AS (
                UPDATE vervfy_b2.account_deletion_items i
                   SET status='leased',
                       lease_token=pg_catalog.gen_random_uuid(),
                       lease_expires_at=pg_catalog.clock_timestamp()
                           + pg_catalog.make_interval(secs=>p_lease_seconds),
                       attempt_count=i.attempt_count+1,
                       last_attempt_at=pg_catalog.clock_timestamp(),
                       failure_code=CASE
                           WHEN i.status IN ('leased','deleting','verifying')
                           THEN 'lease_expired'
                           ELSE i.failure_code
                       END,
                       updated_at=pg_catalog.clock_timestamp()
                  FROM candidates c
                 WHERE i.request_id=c.request_id AND i.object_id=c.object_id
                RETURNING i.*
            ),
            request_updates AS (
                UPDATE vervfy_b2.account_deletion_requests r
                   SET status='processing',updated_at=pg_catalog.clock_timestamp()
                 WHERE r.id IN (SELECT DISTINCT c.request_id FROM claimed c)
                RETURNING r.id
            )
            SELECT c.request_id,c.object_id,c.object_key,
                   c.provider_version_id,c.size,c.digest,c.content_type,c.attempt_count,c.lease_token
            FROM claimed c
            JOIN request_updates u ON u.id=c.request_id
            JOIN vervfy_b2.account_deletion_requests r ON r.id=c.request_id;
        END
        $b2$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.mark_account_deletion_deleting(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            UPDATE vervfy_b2.account_deletion_items
               SET status='deleting',updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id
               AND status='leased' AND source_state='ready'
               AND lease_token=p_lease_token
               AND lease_expires_at>pg_catalog.clock_timestamp();
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
        END
        $b2$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.mark_account_deletion_verifying(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            UPDATE vervfy_b2.account_deletion_items
               SET status='verifying',updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id
               AND status='deleting' AND source_state='ready'
               AND lease_token=p_lease_token
               AND lease_expires_at>pg_catalog.clock_timestamp();
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
        END
        $b2$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.mark_account_deletion_done(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            UPDATE vervfy_b2.account_deletion_items
               SET status='done',verified_absent_at=pg_catalog.clock_timestamp(),
                   lease_token=NULL,lease_expires_at=NULL,failure_code=NULL,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id
               AND status='verifying' AND source_state='ready'
               AND lease_token=p_lease_token
               AND lease_expires_at>pg_catalog.clock_timestamp();
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
        END
        $b2$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.retry_account_deletion_item(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid,
            p_failure_code text,p_retry_seconds integer
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            IF p_failure_code IS NULL OR p_failure_code NOT IN (
                'provider_timeout','provider_rejected','unexpected_version',
                'incomplete_listing','identity_mismatch','database_conflict',
                'lease_expired','manual_review'
            ) OR p_retry_seconds IS NULL OR p_retry_seconds NOT BETWEEN 5 AND 86400 THEN
                RAISE EXCEPTION 'Invalid B2 deletion retry metadata'
                    USING ERRCODE='22023';
            END IF;
            UPDATE vervfy_b2.account_deletion_items
               SET status=CASE WHEN attempt_count>=100 THEN 'held' ELSE 'retry' END,
                   next_attempt_at=pg_catalog.clock_timestamp()
                       + pg_catalog.make_interval(secs=>p_retry_seconds),
                   lease_token=NULL,lease_expires_at=NULL,
                   failure_code=CASE WHEN attempt_count>=100
                                     THEN 'manual_review' ELSE p_failure_code END,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id
               AND status IN ('leased','deleting','verifying')
               AND lease_token=p_lease_token;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
        END
        $b2$
    """)
    op.execute("""
        CREATE FUNCTION vervfy_b2.hold_account_deletion_item(
            p_request_id uuid,p_object_id uuid,p_lease_token uuid,
            p_failure_code text
        ) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $b2$
        BEGIN
            IF p_failure_code IS NULL OR p_failure_code NOT IN (
                'provider_rejected','unexpected_version','incomplete_listing',
                'identity_mismatch','database_conflict','manual_review'
            ) THEN
                RAISE EXCEPTION 'Invalid B2 deletion hold reason'
                    USING ERRCODE='22023';
            END IF;
            UPDATE vervfy_b2.account_deletion_items
               SET status='held',lease_token=NULL,lease_expires_at=NULL,
                   failure_code=p_failure_code,
                   updated_at=pg_catalog.clock_timestamp()
             WHERE request_id=p_request_id AND object_id=p_object_id
               AND status IN ('leased','deleting','verifying')
               AND lease_token=p_lease_token;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'B2 deletion lease is stale'
                    USING ERRCODE='55000';
            END IF;
            PERFORM vervfy_b2.refresh_account_deletion_request(p_request_id);
        END
        $b2$
    """)

    b2_worker_functions = (
        "vervfy_b2.claim_account_deletion_items(integer,integer)",
        "vervfy_b2.mark_account_deletion_deleting(uuid,uuid,uuid)",
        "vervfy_b2.mark_account_deletion_verifying(uuid,uuid,uuid)",
        "vervfy_b2.mark_account_deletion_done(uuid,uuid,uuid)",
        "vervfy_b2.retry_account_deletion_item(uuid,uuid,uuid,text,integer)",
        "vervfy_b2.hold_account_deletion_item(uuid,uuid,uuid,text)",
    )
    op.execute(
        "REVOKE ALL ON FUNCTION vervfy_b2.refresh_account_deletion_request(uuid) FROM PUBLIC"
    )
    for signature in b2_worker_functions:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {WORKER}")

    # The trigger owner can read the protected B2 ledger only through the
    # reviewed tenant policies. It cannot mutate the immutable ledger. It
    # grants temporary EXECUTE to the migration login while still owning the
    # functions; the login needs that privilege only to attach the triggers.
    for signature in (
        "vervfy_b2.guard_account_owned_insert()",
        "vervfy_b2.enqueue_account_deletion()",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.enqueue_account_deletion() "
        "TO vervfy_prod_migrator"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION vervfy_b2.guard_account_owned_insert() "
        "TO vervfy_prod_migrator"
    )
    op.execute("RESET ROLE")
    op.execute(f"GRANT USAGE ON SCHEMA vervfy_b2 TO {WORKER}")

    # The migration login owns public.users and the B2 ledger tables, so it
    # attaches the triggers. The function owner then removes the temporary
    # EXECUTE grants before the transaction commits.
    op.execute("""
        CREATE TRIGGER b2_enqueue_account_deletion
        BEFORE DELETE ON public.users
        FOR EACH ROW EXECUTE FUNCTION vervfy_b2.enqueue_account_deletion()
    """)
    for table in ("objects","track_objects","artwork_objects"):
        op.execute(
            f"CREATE TRIGGER b2_account_owner_insert_guard BEFORE INSERT "
            f"ON vervfy_b2.{table} FOR EACH ROW "
            f"EXECUTE FUNCTION vervfy_b2.guard_account_owned_insert()"
        )
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION vervfy_b2.enqueue_account_deletion() "
        "FROM vervfy_prod_migrator"
    )
    op.execute(
        "REVOKE EXECUTE ON FUNCTION vervfy_b2.guard_account_owned_insert() "
        "FROM vervfy_prod_migrator"
    )
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA vervfy_b2 FROM {OWNER}")

    # recording_claims intentionally has no FK to public.users because it
    # participates in the storage reservation protocol. Remove its
    # account-associated metadata through a narrow tenant-bound procedure.
    # CREATE and DELETE were provisioned by the DBA before this
    # migration. The migration login has no grant option on this schema.
    op.execute(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    op.execute("""
        CREATE FUNCTION vervfy_storage.queue_account_storage_cleanup(
            p_owner text
        ) RETURNS integer
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
                queued_count integer;
        BEGIN
            IF actor IS NULL OR p_owner IS DISTINCT FROM actor THEN
                RAISE EXCEPTION 'Account storage cleanup denied'
                    USING ERRCODE='42501';
            END IF;
            -- Serialize the tenant-wide snapshot with every managed-object
            -- insert, using the same lock key as the B2 ledger guards.
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(actor, 94855734117977)
            );
            INSERT INTO vervfy_storage.cleanup_jobs(
                object_id,requested_by,state
            )
            SELECT id,actor,
                   CASE WHEN classification='legacy'
                          OR state IN ('reserved','uploading','hold')
                        THEN 'held' ELSE 'pending' END
              FROM vervfy_storage.objects
             WHERE tenant_id=actor
            ON CONFLICT(object_id) DO NOTHING;
            GET DIAGNOSTICS queued_count=ROW_COUNT;
            RETURN queued_count;
        END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION "
        "vervfy_storage.queue_account_storage_cleanup(text) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "vervfy_storage.queue_account_storage_cleanup(text) TO app_runtime"
    )
    op.execute("""
        CREATE FUNCTION vervfy_storage.delete_account_recording_claims(
            p_owner text
        ) RETURNS integer
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE actor text:=current_setting('app.current_user_id',true);
                deleted_count integer;
        BEGIN
            IF actor IS NULL OR p_owner IS DISTINCT FROM actor THEN
                RAISE EXCEPTION 'Account recording-claim deletion denied'
                    USING ERRCODE='42501';
            END IF;
            DELETE FROM vervfy_storage.recording_claims
             WHERE tenant_id=actor;
            GET DIAGNOSTICS deleted_count=ROW_COUNT;
            RETURN deleted_count;
        END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION "
        "vervfy_storage.delete_account_recording_claims(text) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "vervfy_storage.delete_account_recording_claims(text) TO app_runtime"
    )
    op.execute("""
        CREATE FUNCTION vervfy_storage.guard_account_storage_insert()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF NEW.tenant_id IS NULL THEN
                RETURN NEW;
            END IF;
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(NEW.tenant_id, 94855734117977)
            );
            PERFORM 1 FROM public.users WHERE id=NEW.tenant_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Storage account is unavailable'
                    USING ERRCODE='42501';
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION "
        "vervfy_storage.guard_account_storage_insert() FROM PUBLIC"
    )
    # The lifecycle owner owns the trigger function, but not the objects table.
    # Grant EXECUTE only long enough for the migration login to attach the
    # trigger using its DBA-provisioned schema USAGE and table TRIGGER grants.
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "vervfy_storage.guard_account_storage_insert() TO vervfy_prod_migrator"
    )
    op.execute("RESET ROLE")
    op.execute("""
        CREATE TRIGGER storage_account_owner_insert_guard
        BEFORE INSERT ON vervfy_storage.objects
        FOR EACH ROW EXECUTE FUNCTION
            vervfy_storage.guard_account_storage_insert()
    """)
    op.execute(f"SET LOCAL ROLE {LIFECYCLE_OWNER}")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION "
        "vervfy_storage.guard_account_storage_insert() FROM vervfy_prod_migrator"
    )
    op.execute("RESET ROLE")

    trigger_contract = bind.execute(sa.text("""
        SELECT
          EXISTS (
            SELECT 1 FROM pg_catalog.pg_trigger
            WHERE tgrelid='vervfy_storage.objects'::regclass
              AND tgname='storage_account_owner_insert_guard'
              AND NOT tgisinternal
              AND tgenabled <> 'D'
          ),
          pg_catalog.has_function_privilege(
            'vervfy_prod_migrator',
            'vervfy_storage.guard_account_storage_insert()','EXECUTE'
          )
    """)).one()
    if tuple(trigger_contract) != (True, False):
        raise RuntimeError(
            "0057 storage insert guard must be installed with no lingering "
            "migration-login function EXECUTE grant"
        )

    # The DBA postflight removes temporary schema/table/role grants after this
    # revision commits; lifecycle-owner DELETE remains narrowly scoped.
    # Verify the gate is closed and runtime/worker roles have no direct access.
    op.execute(f"SET LOCAL ROLE {OWNER}")
    gate = bind.execute(sa.text(
        "SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton"
    )).scalar_one()
    op.execute("RESET ROLE")
    if gate is not False:
        raise RuntimeError("0057 B2 account-deletion gate did not remain closed")
    for role in ("app_runtime", WORKER, LIFECYCLE_OWNER):
        access = bind.execute(sa.text("""
            SELECT
              has_table_privilege(:role,'vervfy_b2.account_deletion_gate','SELECT')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_gate','INSERT')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_gate','UPDATE')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_gate','DELETE')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_requests','SELECT')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_requests','INSERT')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_requests','UPDATE')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_requests','DELETE')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_items','SELECT')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_items','INSERT')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_items','UPDATE')
              OR has_table_privilege(:role,'vervfy_b2.account_deletion_items','DELETE')
        """), {"role": role}).scalar_one()
        if access:
            raise RuntimeError(f"0057 unexpected direct B2 deletion table access for {role}")

    worker_functions_ok = bind.execute(sa.text("""
        SELECT
          has_function_privilege(:worker,
            'vervfy_b2.claim_account_deletion_items(integer,integer)','EXECUTE')
          AND NOT has_function_privilege('app_runtime',
            'vervfy_b2.claim_account_deletion_items(integer,integer)','EXECUTE')
    """), {"worker": WORKER}).scalar_one()
    if not worker_functions_ok:
        raise RuntimeError("0057 B2 worker function grants are incomplete")

    activation_access_ok = bind.execute(sa.text("""
        SELECT
          has_function_privilege(:migrator,
            'vervfy_b2.set_account_deletion_enabled(boolean)','EXECUTE')
          AND NOT has_function_privilege(:worker,
            'vervfy_b2.set_account_deletion_enabled(boolean)','EXECUTE')
          AND NOT has_function_privilege('app_runtime',
            'vervfy_b2.set_account_deletion_enabled(boolean)','EXECUTE')
    """), {"migrator": MIGRATOR, "worker": WORKER}).scalar_one()
    if not activation_access_ok:
        raise RuntimeError("0057 B2 gate activation is not restricted to the migration login")


def downgrade():
    raise RuntimeError("0057 is forward-only: account-deletion obligations must be retained")
