"""Require verified digests and protect recording claims during cleanup."""

import sqlalchemy as sa
from alembic import op

revision = "0057_cleanup_integrity_claim_guards"
down_revision = "0056_managed_storage_cleanup_gate"
branch_labels = None
depends_on = None

OWNER = "vervfy_storage_lifecycle_owner"
WORKER = "storage_cleanup_worker"
RUNTIME = "app_runtime"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0057 requires PostgreSQL")
    if bind.execute(sa.text("SELECT current_schema()")).scalar_one() != "public":
        raise RuntimeError("0057 requires the public application schema")

    roles = set(bind.execute(sa.text("""
        SELECT rolname FROM pg_catalog.pg_roles
        WHERE rolname IN (:owner,:worker,:runtime)
    """), {"owner": OWNER, "worker": WORKER, "runtime": RUNTIME}).scalars())
    if roles != {OWNER, WORKER, RUNTIME}:
        raise RuntimeError("0057 requires the reviewed cleanup roles")
    if not bind.execute(
        sa.text("SELECT pg_catalog.pg_has_role(current_user,:owner,'SET')"),
        {"owner": OWNER},
    ).scalar_one():
        raise RuntimeError("0057 migration login cannot SET ROLE to lifecycle owner")

    definition = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_functiondef(
            'vervfy_storage.claim_next_cleanup()'::regprocedure
        )
    """)).scalar_one()
    owner = bind.execute(sa.text("""
        SELECT pg_catalog.pg_get_userbyid(p.proowner)
        FROM pg_catalog.pg_proc p
        WHERE p.oid=pg_catalog.to_regprocedure(
            'vervfy_storage.claim_next_cleanup()'
        )
    """)).scalar_one_or_none()
    if owner != OWNER:
        raise RuntimeError("0057 cleanup claim function has an unexpected owner")

    marker = """                IF vervfy_storage._has_references(obj.path) THEN"""
    guarded = """                -- A successful upload flag is not an integrity proof. Require
                -- the independently verified digest before any physical deletion.
                IF obj.integrity_state IS DISTINCT FROM 'verified'
                   OR obj.expected_sha256 IS NULL
                   OR obj.expected_sha256 !~ '^[0-9a-f]{64}$' THEN
                    UPDATE vervfy_storage.cleanup_jobs
                    SET state='held',claim_token=NULL,lease_until=NULL,
                        error_code='integrity_unverified'
                    WHERE cleanup_jobs.object_id=candidate;
                    CONTINUE;
                END IF;

                -- Protect every bound recording claim regardless of state,
                -- including uploaded and complete claims. Legacy rows remain
                -- unbound by the recording-claim schema.
                IF EXISTS (
                    SELECT 1 FROM vervfy_storage.recording_claims AS recording_claim
                    WHERE recording_claim.object_id=obj.id
                       OR recording_claim.object_path=obj.path
                ) THEN
                    UPDATE vervfy_storage.cleanup_jobs
                    SET state='held',claim_token=NULL,lease_until=NULL,
                        error_code='recording_claimed'
                    WHERE cleanup_jobs.object_id=candidate;
                    CONTINUE;
                END IF;

""" + marker
    if definition.count(marker) != 1:
        raise RuntimeError("0057 could not identify the reviewed cleanup reference guard")

    # The 0056 definition already contains the dedicated-worker and closed-gate
    # checks. Replace only the unique pre-reference point, preserving all other
    # eligibility, locking, lease, retry, and privilege behavior.
    guarded_definition = definition.replace(marker, guarded, 1)
    op.execute(f"SET LOCAL ROLE {OWNER}")
    op.execute(guarded_definition)
    op.execute("RESET ROLE")

    access = bind.execute(sa.text("""
        SELECT
            has_function_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.claim_next_cleanup()','EXECUTE'
            ) AS worker_claim,
            has_function_privilege(
                'app_runtime',
                'vervfy_storage.claim_next_cleanup()','EXECUTE'
            ) AS runtime_claim,
            has_table_privilege(
                'vervfy_storage_lifecycle_owner',
                'vervfy_storage.recording_claims','SELECT'
            ) AS owner_reads_claims,
            has_table_privilege(
                'storage_cleanup_worker',
                'vervfy_storage.recording_claims','SELECT'
            ) AS worker_reads_claims,
            pg_catalog.pg_get_userbyid(p.proowner) AS function_owner
        FROM pg_catalog.pg_proc p
        WHERE p.oid='vervfy_storage.claim_next_cleanup()'::regprocedure
    """)).one()
    if (
        not access.worker_claim
        or access.runtime_claim
        or not access.owner_reads_claims
        or access.worker_reads_claims
        or access.function_owner != OWNER
    ):
        raise RuntimeError("0057 cleanup claim privileges are not least-privilege")

    gate_open = bind.execute(sa.text("""
        SELECT vervfy_storage.cleanup_gate_is_open()
    """)).scalar_one()
    if gate_open:
        raise RuntimeError("0057 requires the cleanup activation gate to remain closed")


def downgrade():
    raise RuntimeError(
        "0057 is forward-only: cleanup integrity and recording-claim guards "
        "must not be removed"
    )
