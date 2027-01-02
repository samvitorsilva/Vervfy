"""Digest-approved ownership attribution for held legacy storage rows."""

from __future__ import annotations

import copy
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from storage_inventory import InventoryBlocked, plan_digest
from storage_namespace import NamespaceBinding

OWNER = "vervfy_storage_lifecycle_owner"
DEFAULT_MIGRATION_ROLE = "vervfy_prod_migrator"
MAX_AGE = timedelta(minutes=15)
_SAFE_PATH = re.compile(r"^[^/\\\x00-\x1f\x7f]+(?:/[^/\\\x00-\x1f\x7f]+)*$")


def _safe_legacy_path(path: object) -> bool:
    return (
        isinstance(path, str)
        and bool(path)
        and len(path) <= 600
        and bool(_SAFE_PATH.fullmatch(path))
        and not path.startswith("v2/")
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _identity(connection, migration_role: str) -> None:
    if connection.dialect.name != "postgresql" or not connection.in_transaction():
        raise InventoryBlocked("An explicit PostgreSQL transaction is required")
    role = connection.execute(
        text("""
            SELECT current_user=session_user, rolname,
                   rolsuper OR rolbypassrls,
                   pg_catalog.pg_has_role(current_user,:owner,'SET')
            FROM pg_catalog.pg_roles
            WHERE rolname=current_user
        """),
        {"owner": OWNER},
    ).one_or_none()
    if role is None or tuple(role) != (True, migration_role, False, True):
        raise InventoryBlocked(
            "A restricted direct migration login with SET owner capability is required"
        )
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise InventoryBlocked("Legacy ownership requires READ COMMITTED")
    connection.exec_driver_sql("SET LOCAL lock_timeout='1000ms'")
    connection.exec_driver_sql("SET LOCAL statement_timeout='5000ms'")


def _snapshot(
    connection,
    binding: NamespaceBinding,
    migration_role: str,
) -> dict:
    _identity(connection, migration_role)
    revisions = connection.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if len(revisions) != 1:
        raise InventoryBlocked("A single Alembic revision is required")
    owner_column_access = connection.execute(text("""
        SELECT
            pg_catalog.has_column_privilege(
                :owner,'public.tracks','user_id','SELECT'
            ),
            pg_catalog.has_column_privilege(
                :owner,'public.artist_photos','user_id','SELECT'
            ),
            pg_catalog.has_column_privilege(
                :owner,'public.upload_jobs','user_id','SELECT'
            )
    """), {"owner": OWNER}).one()
    if tuple(owner_column_access) != (True, True, True):
        raise InventoryBlocked(
            "DBA-provisioned SELECT(user_id) on the three reference tables "
            "is required for ownership attribution"
        )

    with connection.begin_nested():
        connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
        namespace = connection.execute(text("""
            SELECT namespace_id::text,environment,endpoint,bucket,
                   physical_cleanup_enabled
            FROM vervfy_storage.namespaces WHERE id=1
        """)).one_or_none()
        expected_namespace = [
            str(binding.namespace_id),
            binding.environment,
            binding.endpoint,
            binding.bucket,
            False,
        ]
        if namespace is None or list(namespace) != expected_namespace:
            raise InventoryBlocked("Immutable namespace mismatch or cleanup enabled")

        cleanup_gate_exists = connection.execute(
            text("""
                SELECT pg_catalog.to_regclass(
                    'vervfy_storage.cleanup_gate'
                ) IS NOT NULL
            """)
        ).scalar_one()
        cleanup_gate_enabled = None
        if cleanup_gate_exists:
            cleanup_gate_enabled = connection.execute(text("""
                SELECT enabled FROM vervfy_storage.cleanup_gate
                WHERE singleton
            """)).scalar_one()
            if cleanup_gate_enabled:
                raise InventoryBlocked("Supabase physical cleanup must remain disabled")

        references = connection.execute(text("""
            SELECT source,path,owner_id FROM (
                SELECT 'track_audio'::text AS source,t.storage_path::text AS path,
                       t.user_id::text AS owner_id
                FROM public.tracks t WHERE t.storage_path IS NOT NULL
                UNION ALL
                SELECT 'track_cover',t.cover_path::text,t.user_id::text
                FROM public.tracks t WHERE t.cover_path IS NOT NULL
                UNION ALL
                SELECT 'artist_photo',p.storage_path::text,p.user_id::text
                FROM public.artist_photos p WHERE p.storage_path IS NOT NULL
                UNION ALL
                SELECT 'upload_job',j.storage_path::text,j.user_id::text
                FROM public.upload_jobs j WHERE j.storage_path IS NOT NULL
            ) refs
            ORDER BY path COLLATE "C",source,owner_id COLLATE "C"
        """)).mappings().all()
        objects = connection.execute(text("""
            SELECT o.id::text AS id,o.namespace_id,o.tenant_id,o.path,o.kind,
                   o.classification,o.state,o.reservation_token::text
                       AS reservation_token,o.upload_verified,
                   j.state AS cleanup_state,j.requested_by
            FROM vervfy_storage.objects o
            LEFT JOIN vervfy_storage.cleanup_jobs j ON j.object_id=o.id
            WHERE o.namespace_id=1 AND o.classification='legacy'
            ORDER BY o.path COLLATE "C"
        """)).mappings().all()
        connection.exec_driver_sql("RESET ROLE")

    return {
        "revision": revisions[0],
        "namespace": expected_namespace,
        "cleanup_gate_enabled": cleanup_gate_enabled,
        "references": [dict(row) for row in references],
        "objects": [dict(row) for row in objects],
    }


def _classify(snapshot: dict) -> tuple[list[dict], list[dict]]:
    references_by_path: dict[str, list[dict]] = {}
    for reference in snapshot["references"]:
        references_by_path.setdefault(reference["path"], []).append(reference)

    assignments = []
    unresolved = []
    for obj in snapshot["objects"]:
        if obj["tenant_id"] is not None:
            continue

        reason = None
        path = obj["path"]
        refs = references_by_path.get(path, [])
        owners = {ref["owner_id"] for ref in refs if ref["owner_id"]}
        if (
            obj["kind"] != "legacy"
            or obj["classification"] != "legacy"
            or obj["state"] != "hold"
            or obj["reservation_token"] is not None
            or obj["upload_verified"]
        ):
            reason = "unsafe_legacy_record"
        elif (
            not _safe_legacy_path(path)
        ):
            reason = "unsafe_or_managed_path"
        elif not refs:
            reason = "unreferenced"
        elif any(not ref["owner_id"] for ref in refs) or len(owners) != 1:
            reason = "ambiguous_references"
        elif obj["cleanup_state"] not in (None, "held"):
            reason = "cleanup_not_held"
        elif (
            obj["requested_by"] is not None
            and obj["requested_by"] not in owners
        ):
            reason = "cleanup_owner_conflict"

        if reason is None:
            assignments.append(
                {"id": obj["id"], "path": path, "tenant_id": next(iter(owners))}
            )
        else:
            unresolved.append(
                {"id": obj["id"], "path": path, "reason": reason}
            )
    assignments.sort(key=lambda row: row["path"])
    unresolved.sort(key=lambda row: row["path"])
    return assignments, unresolved


def plan_legacy_ownership(
    connection,
    binding: NamespaceBinding,
    *,
    expected_assignment_count: int | None = None,
    migration_role: str = DEFAULT_MIGRATION_ROLE,
    now: datetime | None = None,
) -> dict:
    snapshot = _snapshot(connection, binding, migration_role)
    assignments, unresolved = _classify(snapshot)
    if (
        expected_assignment_count is not None
        and len(assignments) != expected_assignment_count
    ):
        raise InventoryBlocked(
            "Provable ownership count differs from approval "
            f"(expected {expected_assignment_count}, found {len(assignments)})"
        )
    return {
        "version": 1,
        "planned_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
        "snapshot": snapshot,
        "assignments": assignments,
        "unresolved": unresolved,
    }


def _after_snapshot(snapshot: dict, assignments: list[dict]) -> dict:
    after = copy.deepcopy(snapshot)
    by_id = {row["id"]: row for row in after["objects"]}
    for assignment in assignments:
        by_id[assignment["id"]]["tenant_id"] = assignment["tenant_id"]
    return after


def apply_legacy_ownership(
    connection,
    binding: NamespaceBinding,
    plan: dict,
    approved_digest: str,
    *,
    migration_role: str = DEFAULT_MIGRATION_ROLE,
    now: datetime | None = None,
) -> int:
    if plan_digest(plan) != approved_digest:
        raise InventoryBlocked("Plan digest does not match independent approval")
    if (
        set(plan) != {"version", "planned_at", "snapshot", "assignments", "unresolved"}
        or type(plan["version"]) is not int
        or plan["version"] != 1
    ):
        raise InventoryBlocked("Unknown legacy ownership plan format")
    planned_at = datetime.fromisoformat(plan["planned_at"])
    current_time = now or datetime.now(UTC)
    if (
        planned_at.tzinfo is None
        or not timedelta(0) <= current_time - planned_at <= MAX_AGE
    ):
        raise InventoryBlocked("Legacy ownership plan is expired or future dated")
    assignments, unresolved = _classify(plan["snapshot"])
    if plan["assignments"] != assignments or plan["unresolved"] != unresolved:
        raise InventoryBlocked("Legacy ownership plan contents are inconsistent")
    if plan["snapshot"]["namespace"] != [
        str(binding.namespace_id),
        binding.environment,
        binding.endpoint,
        binding.bucket,
        False,
    ]:
        raise InventoryBlocked("Legacy ownership plan namespace differs from target")
    if not connection.in_transaction():
        raise InventoryBlocked("Legacy ownership requires an explicit transaction")

    with connection.begin_nested():
        _identity(connection, migration_role)
        connection.exec_driver_sql("""
            LOCK TABLE public.tracks,public.artist_photos,public.upload_jobs,
                       vervfy_storage.objects,vervfy_storage.cleanup_jobs
            IN SHARE ROW EXCLUSIVE MODE
        """)
        actual = _snapshot(connection, binding, migration_role)
        if actual != plan["snapshot"]:
            raise InventoryBlocked("References or ledger changed; create a fresh plan")

        if assignments:
            with connection.begin_nested():
                connection.exec_driver_sql(f"SET LOCAL ROLE {OWNER}")
                for assignment in assignments:
                    result = connection.execute(
                        text("""
                            UPDATE vervfy_storage.objects
                            SET tenant_id=:tenant_id
                            WHERE id=:id AND namespace_id=1
                              AND path=:path AND tenant_id IS NULL
                              AND kind='legacy' AND classification='legacy'
                              AND state='hold' AND reservation_token IS NULL
                              AND NOT upload_verified
                        """),
                        assignment,
                    )
                    if result.rowcount != 1:
                        raise InventoryBlocked(
                            "Legacy ownership row changed; create a fresh plan"
                        )
                connection.exec_driver_sql("RESET ROLE")

        after = _snapshot(connection, binding, migration_role)
        if after != _after_snapshot(plan["snapshot"], assignments):
            raise InventoryBlocked("Legacy ownership postcondition failed")
        return len(assignments)
