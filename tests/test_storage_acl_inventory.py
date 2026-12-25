"""Regression tests for the installed production storage ACL allowlist."""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from scripts.upload_job_security import UPLOAD_JOB_WRITER_LOCK_ID

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storage_production_runner_acl_test",
    ROOT / "scripts/storage_production_migration.py",
)
RUNNER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = RUNNER
SPEC.loader.exec_module(RUNNER)

OWNER = "vervfy_storage_lifecycle_owner"
EXECUTOR = "vervfy_storage_cleanup"
WORKER = "storage_cleanup_worker"
CLEANUP_GATE_REVISION = "0056_managed_storage_cleanup_gate"
CLEANUP_GATE_FUNCTIONS = (
    "cleanup_gate_is_open()",
    "cleanup_enabled(p_id uuid, p_environment text, p_endpoint text, p_bucket text)",
    "set_cleanup_enabled(p_enabled boolean)",
)

OWNER_FUNCTIONS = (
    "guard_namespace()",
    "validate_namespace(p_id uuid, p_environment text, p_endpoint text, p_bucket text)",
    "_has_references(p_path text)",
    "_queue(p_object uuid, p_actor text)",
    "reserve_object(p_kind text, p_extension text)",
    "advance_upload(p_object uuid, p_token uuid, p_next text)",
    "request_cleanup(p_object uuid)",
    "guard_references()",
    "retire_candidate(p_object uuid)",
    "claim_cleanup(p_object uuid)",
    "claim_next_cleanup()",
    "complete_cleanup(p_object uuid, p_token uuid)",
    "retry_cleanup(p_object uuid, p_token uuid, p_error_code text)",
)
EXECUTOR_FUNCTIONS = (
    "claim_cleanup(p_object uuid)",
    "claim_next_cleanup()",
    "complete_cleanup(p_object uuid, p_token uuid)",
    "retire_candidate(p_object uuid)",
    "retry_cleanup(p_object uuid, p_token uuid, p_error_code text)",
    "validate_namespace(p_id uuid, p_environment text, p_endpoint text, p_bucket text)",
)


def acl(role, kind, name, privilege):
    return SimpleNamespace(
        role_name=role,
        object_type=kind,
        object_name=name,
        privilege_type=privilege,
        is_grantable=False,
    )


def inventory_connection(
    *,
    revision="0031_cleanup_retry_limits",
    extra_acl=(),
    extra_owner=(),
    defaults=(),
    extra_effective_relation=(),
    extra_effective_column=(),
    extra_effective_sequence=(),
    extra_effective_function=(),
    unsafe_schema=None,
    b2_runtime_api=False,
    b2_direct_upload=False,
    runtime_direct_table=False,
    upload_job_direct_access=(False, False, False, False),
    upload_job_function_overrides=None,
    reconciliation_function_overrides=None,
):
    def has_revision(revisions):
        return [revision] in revisions

    b2_runtime_api = b2_runtime_api or has_revision(RUNNER.B2_RUNTIME_REVISIONS)
    held_artwork_api = has_revision(RUNNER.HELD_ARTWORK_REVISIONS)
    multi_account_inventory = has_revision(RUNNER.MULTI_ACCOUNT_REVISIONS)
    rows = [
        acl(OWNER, "SCHEMA", "vervfy_storage", "USAGE"),
        acl(OWNER, "SCHEMA", "public", "USAGE"),
        acl(EXECUTOR, "SCHEMA", "vervfy_storage", "USAGE"),
    ]
    for table, privileges in {
        "vervfy_storage.namespaces": ("SELECT",),
        "vervfy_storage.objects": ("SELECT", "INSERT", "UPDATE"),
        "vervfy_storage.cleanup_jobs": ("SELECT", "INSERT", "UPDATE"),
    }.items():
        rows.extend(acl(OWNER, "TABLE", table, p) for p in privileges)
    for table, column in (
        ("public.users", "id"),
        ("public.tracks", "storage_path"),
        ("public.tracks", "cover_path"),
        ("public.artist_photos", "storage_path"),
        ("public.upload_jobs", "storage_path"),
    ):
        rows.append(acl(OWNER, "COLUMN", f"{table}.{column}", "SELECT"))
    if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS):
        rows.append(
            acl(OWNER, "COLUMN", "public.tracks.size_bytes", "SELECT")
        )
        rows.extend(
            acl(
                OWNER,
                "COLUMN",
                f"vervfy_storage.recording_claims.{column}",
                "UPDATE",
            )
            for column in (
                "state",
                "provider_id",
                "object_id",
                "object_path",
                "reservation_token",
                "size_bytes",
                "sha256",
                "content_type",
                "lease_token",
                "lease_expires_at",
            )
        )
    rows.extend(
        acl(OWNER, "FUNCTION", f"vervfy_storage.{signature}", "EXECUTE")
        for signature in OWNER_FUNCTIONS
    )
    if revision == CLEANUP_GATE_REVISION:
        rows.extend(
            acl(OWNER, "FUNCTION", f"vervfy_storage.{signature}", "EXECUTE")
            for signature in CLEANUP_GATE_FUNCTIONS
        )
        rows.extend(
            acl(OWNER, "TABLE", "vervfy_storage.cleanup_gate", privilege)
            for privilege in ("SELECT", "UPDATE")
        )
        rows.append(acl(WORKER, "SCHEMA", "vervfy_storage", "USAGE"))
        rows.extend(
            acl(WORKER, "FUNCTION", "vervfy_storage." + signature, "EXECUTE")
            for signature in (
                "claim_next_cleanup()",
                "cleanup_enabled(p_id uuid, p_environment text, p_endpoint text, p_bucket text)",
            )
        )
    if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS):
        rows.append(
            acl(
                OWNER,
                "FUNCTION",
                "vervfy_storage.reconcile_verified_recording_claim(p_content text, p_provider text, p_object uuid)",
                "EXECUTE",
            )
        )
    if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS):
        rows.extend(
            acl(
                OWNER,
                "COLUMN",
                f"vervfy_storage.recording_claims.{column}",
                "UPDATE",
            )
            for column in (
                "state",
                "provider_id",
                "object_id",
                "object_path",
                "reservation_token",
                "size_bytes",
                "sha256",
                "content_type",
                "lease_token",
                "lease_expires_at",
            )
        )
    rows.extend(
        acl(EXECUTOR, "FUNCTION", f"vervfy_storage.{signature}", "EXECUTE")
        for signature in EXECUTOR_FUNCTIONS
        if not (revision == CLEANUP_GATE_REVISION and signature == "claim_next_cleanup()")
    )
    if revision in ("0052_upload_job_access", "0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate"):
        rows.extend(
            acl(OWNER, "FUNCTION", f"vervfy_storage.{signature}", "EXECUTE")
            for signature in (
                *RUNNER.UPLOAD_JOB_API_FUNCTIONS,
                *RUNNER.UPLOAD_JOB_WORKER_FUNCTIONS,
            )
        )
        rows.extend(
            acl(WORKER, "FUNCTION", f"vervfy_storage.{signature}", "EXECUTE")
            for signature in (
                *RUNNER.UPLOAD_QUEUE_FUNCTIONS,
                *(
                    RUNNER.UPLOAD_JOB_WORKER_FUNCTIONS
                    if revision == "0052_upload_job_access"
                    else ()
                ),
            )
        )
    rows.extend(extra_acl)
    if b2_runtime_api:
        rows.append(acl(OWNER, "SCHEMA", "vervfy_b2", "USAGE"))
        for table, privileges in {
            "vervfy_b2.policy": ("SELECT", "UPDATE"),
            "vervfy_b2.objects": ("SELECT", "INSERT", "UPDATE"),
            "vervfy_b2.egress": ("SELECT", "INSERT"),
            "vervfy_b2.track_objects": ("SELECT", "INSERT"),
        }.items():
            rows.extend(acl(OWNER, "TABLE", table, p) for p in privileges)
        for column in ("user_id", "id"):
            rows.append(acl(OWNER, "COLUMN", f"public.tracks.{column}", "SELECT"))

    ownership = [
        SimpleNamespace(
            role_name=OWNER,
            object_type="FUNCTION",
            object_name=f"vervfy_storage.{signature}",
        )
        for signature in OWNER_FUNCTIONS
    ]
    if revision == CLEANUP_GATE_REVISION:
        ownership.extend(
            SimpleNamespace(
                role_name=OWNER,
                object_type="FUNCTION",
                object_name=f"vervfy_storage.{signature}",
            )
            for signature in CLEANUP_GATE_FUNCTIONS
        )
        ownership.append(
            SimpleNamespace(
                role_name=OWNER,
                object_type="TABLE",
                object_name="vervfy_storage.cleanup_gate",
            )
        )
    if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS):
        ownership.append(
            SimpleNamespace(
                role_name=OWNER,
                object_type="FUNCTION",
                object_name="vervfy_storage.reconcile_verified_recording_claim(p_content text, p_provider text, p_object uuid)",
            )
        )
    ownership.extend(extra_owner)
    if revision in ("0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate"):
        ownership.append(
            SimpleNamespace(
                role_name=OWNER,
                object_type="TABLE",
                object_name="vervfy_storage.upload_jobs_maintenance_gate",
            )
        )
    b2_functions = (
        "check_combined_quota()",
        "guard_track_link()",
        "require_enabled_actor()",
        "reserve_object(p_id uuid, p_size bigint, p_digest text, p_content_type text)",
        "mark_object_ready(p_id uuid, p_version text)",
        "get_object(p_id uuid)",
        "inventory_match(p_id uuid, p_size bigint, p_version text)",
        *(
            ("charge_egress(p_bytes bigint, p_purpose text)",)
            if has_revision(RUNNER.TRANSFER_REVISIONS)
            else ("charge_egress(p_bytes bigint)",)
        ),
        "reserve_track_object(p_id uuid, p_track text, p_size bigint, p_digest text, p_content_type text)",
        "get_track_object(p_track text)",
    )
    if multi_account_inventory:
        b2_functions += (
            "inventory_matches(p_ids uuid[], p_sizes bigint[], p_versions text[])",
        )
    if held_artwork_api:
        b2_functions += ("has_held_track_artwork(p_track text)",)
    if has_revision(RUNNER.ARTWORK_REVISIONS):
        b2_functions += (
            "reserve_track_artwork(p_id uuid, p_track text, p_size bigint, p_digest text, p_content_type text)",
            "get_track_artwork(p_track text)",
            "reset_track_artwork(p_track text)",
            "guard_artwork_link()",
        )
    if has_revision(RUNNER.ARTWORK_VERSION_REVISIONS):
        b2_functions += (
            "reset_track_artwork_if_version(p_track text, p_version uuid)",
        )
    if b2_direct_upload or revision == "0038_b2_direct_upload" or has_revision(RUNNER.ARTWORK_REVISIONS):
        b2_functions += ("link_ready_track(track text, obj uuid)",)
    if b2_runtime_api:
        ownership.extend(
            SimpleNamespace(
                role_name=OWNER, object_type="FUNCTION", object_name="vervfy_b2." + name
            )
            for name in b2_functions
        )

    first = MagicMock()
    first.all.return_value = rows
    effective_relations = MagicMock()
    effective_relations.all.return_value = list(extra_effective_relation)
    effective_columns = MagicMock()
    effective_columns.all.return_value = list(extra_effective_column) + (
        [
            SimpleNamespace(
                role_name=OWNER,
                object_name="public.tracks.size_bytes",
                privilege_type="SELECT",
            )
        ]
        if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS)
        else []
    )
    effective_sequences = MagicMock()
    effective_sequences.all.return_value = list(extra_effective_sequence)
    effective_functions = MagicMock()
    effective_functions.all.return_value = (
        list(extra_effective_function)
        + [
            SimpleNamespace(role_name=OWNER, object_name="vervfy_b2." + name)
            for name in b2_functions
        ]
        + (
            [
                SimpleNamespace(
                    role_name=OWNER,
                    object_name="vervfy_storage.reconcile_verified_recording_claim(p_content text, p_provider text, p_object uuid)",
                )
            ]
            if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS)
            else []
        )
        if b2_runtime_api
        else list(extra_effective_function)
        + (
            [
                SimpleNamespace(
                    role_name=OWNER,
                    object_name="vervfy_storage.reconcile_verified_recording_claim(p_content text, p_provider text, p_object uuid)",
                )
            ]
            if has_revision(RUNNER.RECORDING_RECOVERY_REVISIONS)
            else []
        )
    )
    runtime_functions = MagicMock()
    runtime_functions.scalars.return_value.all.return_value = [
        "vervfy_b2." + name
        for name in b2_functions[3:]
        if name != "guard_artwork_link()"
    ]
    runtime_schema = MagicMock()
    runtime_schema.scalar_one.return_value = True
    runtime_direct = MagicMock()
    runtime_direct.scalar_one.return_value = runtime_direct_table
    schema_create = MagicMock()
    schema_create.first.return_value = unsafe_schema
    owned = MagicMock()
    owned.all.return_value = ownership
    default_acls = MagicMock()
    default_acls.scalars.return_value.all.return_value = list(defaults)

    installed_revision = MagicMock()
    installed_revision.scalars.return_value.all.return_value = [revision]
    connection = MagicMock()
    calls = [
        first,
        installed_revision,
        effective_relations,
        effective_columns,
        effective_sequences,
        effective_functions,
        schema_create,
        owned,
        default_acls,
    ]
    if revision in (
        "0051_supabase_upload_recon",
        "0052_upload_job_access",
        "0053_upload_job_worker",
        "0054_b2_track_lookup_requires_live_track",
        "0055_listening_duration",
        CLEANUP_GATE_REVISION,
    ):
        reconciliation_access = MagicMock()
        reconciliation_rows = {
            "vervfy_storage." + signature: {
                "owner": OWNER,
                "security_definer": True,
                "proconfig": ["search_path=pg_catalog, pg_temp"],
                "public_execute": False,
                "effective_roles": [OWNER, "app_runtime"],
            }
            for signature in RUNNER.RECONCILIATION_FUNCTION_SIGNATURES
        }
        reconciliation_rows.update(reconciliation_function_overrides or {})
        reconciliation_access.mappings.return_value.all.return_value = [
            {
                "signature": signature,
                **row,
            }
            for signature, row in reconciliation_rows.items()
        ]
        calls[2:2] = [reconciliation_access]
    if revision in ("0052_upload_job_access", "0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate"):
        worker_execute = revision == "0052_upload_job_access"
        function_acl = MagicMock()
        function_acl.mappings.return_value.all.return_value = [
            {
                "owner": OWNER,
                "security_definer": True,
                "proconfig": ["search_path=pg_catalog, pg_temp"],
                "direct_acl": [
                    "app_runtime:EXECUTE:false",
                    *(
                        ["storage_cleanup_worker:EXECUTE:false"]
                        if worker_execute
                        else []
                    ),
                ],
                "effective_roles": [
                    OWNER,
                    "app_runtime",
                    *(
                        ["storage_cleanup_worker"]
                        if worker_execute
                        else []
                    ),
                ],
            }
            for _ in RUNNER.UPLOAD_JOB_WORKER_FUNCTIONS
        ]
        direct_memberships = MagicMock()
        direct_memberships.mappings.return_value.all.return_value = []
        membership_paths = MagicMock()
        membership_paths.mappings.return_value.all.return_value = []
        security_calls = [function_acl, direct_memberships, membership_paths]
        if revision in ("0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate"):
            gate_functions = MagicMock()
            gate_functions.mappings.return_value.all.return_value = [
                {
                    "proname": "assert_upload_jobs_available",
                    "owner": OWNER,
                    "security_definer": True,
                    "proconfig": ["search_path=pg_catalog, pg_temp"],
                    "direct_acl": [
                        "app_runtime:EXECUTE:false",
                        "storage_cleanup_worker:EXECUTE:false",
                    ],
                    "effective_roles": [
                        OWNER,
                        "app_runtime",
                        "storage_cleanup_worker",
                    ],
                    "definition": (
                        f"pg_try_advisory_xact_lock_shared("
                        f"{UPLOAD_JOB_WRITER_LOCK_ID})"
                    ),
                },
                {
                    "proname": "guard_upload_jobs_write",
                    "owner": OWNER,
                    "security_definer": True,
                    "proconfig": ["search_path=pg_catalog, pg_temp"],
                    "direct_acl": [],
                    "effective_roles": [OWNER],
                    "definition": "assert_upload_jobs_available",
                },
                {
                    "proname": "set_upload_jobs_maintenance",
                    "owner": OWNER,
                    "security_definer": True,
                    "proconfig": ["search_path=pg_catalog, pg_temp"],
                    "direct_acl": [],
                    "effective_roles": [OWNER],
                    "definition": "",
                },
            ]
            trigger = MagicMock()
            trigger.one_or_none.return_value = ("O", 31, False, True)
            gate_state = MagicMock()
            gate_state.one_or_none.return_value = (True, 1, False)
            gate_table_acl = MagicMock()
            gate_table_acl.all.return_value = []
            security_calls.extend(
                [gate_functions, trigger, gate_state, gate_table_acl]
            )
        calls[3:3] = security_calls
    if revision in ("0052_upload_job_access", "0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate"):
        direct_access = MagicMock()
        direct_access.one.return_value = SimpleNamespace(
            runtime_table_access=upload_job_direct_access[0],
            runtime_column_access=upload_job_direct_access[1],
            worker_table_access=upload_job_direct_access[2],
            worker_column_access=upload_job_direct_access[3],
        )
        function_grants = {
            "vervfy_storage." + signature: (
                True,
                False,
                False,
            )
            for signature in RUNNER.UPLOAD_JOB_API_FUNCTIONS
        }
        worker_processing_execute = revision == "0052_upload_job_access"
        function_grants.update(
            {
                "vervfy_storage." + signature: (
                    True,
                    worker_processing_execute,
                    False,
                )
                for signature in RUNNER.UPLOAD_JOB_WORKER_FUNCTIONS
            }
        )
        function_grants.update(
            {
                "vervfy_storage." + signature: (False, True, False)
                for signature in RUNNER.UPLOAD_QUEUE_FUNCTIONS
            }
        )
        function_grants.update(upload_job_function_overrides or {})
        function_access = MagicMock()
        function_access.mappings.return_value.all.return_value = [
            {
                "signature": signature,
                "runtime_execute": grants[0],
                "worker_execute": grants[1],
                "cleanup_execute": grants[2],
            }
            for signature, grants in function_grants.items()
        ]
        insert_at = 3 + (
            3
            + (
                4
                if revision in ("0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate")
                else 0
            )
        )
        calls[insert_at:insert_at] = [direct_access, function_access]
    if b2_runtime_api:
        offset = (
            1
            if revision
            in (
                "0051_supabase_upload_recon",
                "0052_upload_job_access",
                "0053_upload_job_worker",
                "0054_b2_track_lookup_requires_live_track",
                "0055_listening_duration",
                CLEANUP_GATE_REVISION,
            )
            else 0
        ) + (
            2
            if revision in ("0052_upload_job_access", "0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate")
            else 0
        ) + (
            3
            if revision in ("0052_upload_job_access", "0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate")
            else 0
        ) + (
            4 if revision in ("0053_upload_job_worker", "0054_b2_track_lookup_requires_live_track", "0055_listening_duration", "0056_managed_storage_cleanup_gate") else 0
        )
        calls[6 + offset : 6 + offset] = [
            runtime_functions,
            runtime_schema,
            runtime_direct,
        ]
        if has_revision(RUNNER.ARTWORK_REVISIONS):
            artwork_direct = MagicMock()
            artwork_direct.scalar_one.return_value = False
            calls.insert(9 + offset, artwork_direct)
    connection.execute.side_effect = calls
    return connection


def check(connection):
    RUNNER._check_storage_acl_inventory(
        connection, owner=OWNER, executor=EXECUTOR, worker=WORKER
    )


class StorageAclInventoryTests(unittest.TestCase):
    def test_accepts_exact_reviewed_storage_acl_inventory(self):
        check(inventory_connection())

    def test_accepts_0056_separately_gated_cleanup_worker_access(self):
        check(inventory_connection(revision=CLEANUP_GATE_REVISION))

    def test_0056_rejects_worker_access_to_cleanup_activation(self):
        with self.assertRaisesRegex(RuntimeError, "Unexpected direct storage capability ACL"):
            check(
                inventory_connection(
                    revision=CLEANUP_GATE_REVISION,
                    extra_acl=(
                        acl(
                            WORKER,
                            "FUNCTION",
                            "vervfy_storage.set_cleanup_enabled(p_enabled boolean)",
                            "EXECUTE",
                        ),
                    ),
                )
            )

    def test_accepts_0052_function_only_upload_job_access(self):
        check(inventory_connection(revision="0052_upload_job_access"))

    def test_0051_replaced_functions_are_runtime_and_owner_only(self):
        check(inventory_connection(revision="0051_supabase_upload_recon"))

    def test_0051_rejects_unintended_replaced_function_privileges(self):
        signature = "vervfy_storage.advance_upload(uuid,uuid,text)"
        for override in (
            {"public_execute": True},
            {"effective_roles": [OWNER, "app_runtime", WORKER]},
            {"effective_roles": [OWNER, "app_runtime", "anon"]},
            {"proconfig": []},
            {"security_definer": False},
        ):
            with self.subTest(override=override), self.assertRaisesRegex(
                RuntimeError, "Replaced recording/upload functions"
            ):
                check(
                    inventory_connection(
                        revision="0051_supabase_upload_recon",
                        reconciliation_function_overrides={
                            signature: {
                                "owner": OWNER,
                                "security_definer": True,
                                "proconfig": [
                                    "search_path=pg_catalog, pg_temp"
                                ],
                                "public_execute": False,
                                "effective_roles": [OWNER, "app_runtime"],
                                **override,
                            }
                        },
                    )
                )

    def test_0052_rejects_runtime_or_worker_direct_upload_job_access(self):
        for direct_access in (
            (True, False, False, False),
            (False, True, False, False),
            (False, False, True, False),
            (False, False, False, True),
        ):
            with self.subTest(direct_access=direct_access), self.assertRaisesRegex(
                RuntimeError, "function-only"
            ):
                check(
                    inventory_connection(
                        revision="0052_upload_job_access",
                        upload_job_direct_access=direct_access,
                    )
                )

    def test_0052_rejects_worker_access_to_tenant_api_functions(self):
        with self.assertRaisesRegex(RuntimeError, "function grants"):
            check(
                inventory_connection(
                    revision="0052_upload_job_access",
                    upload_job_function_overrides={
                        "vervfy_storage.get_upload_job_status(p_id text)": (
                            True,
                            True,
                            False,
                        )
                    },
                )
            )

    def test_accepts_0053_worker_lease_only_access(self):
        check(inventory_connection(revision="0053_upload_job_worker"))

    def test_0053_rejects_runtime_or_worker_direct_upload_job_access(self):
        for direct_access in (
            (True, False, False, False),
            (False, True, False, False),
            (False, False, True, False),
            (False, False, False, True),
        ):
            with self.subTest(direct_access=direct_access), self.assertRaisesRegex(
                RuntimeError, "function-only"
            ):
                check(
                    inventory_connection(
                        revision="0053_upload_job_worker",
                        upload_job_direct_access=direct_access,
                    )
                )

    def test_0053_rejects_worker_processing_function_access(self):
        signature = (
            "vervfy_storage."
            + RUNNER.UPLOAD_JOB_WORKER_FUNCTIONS[0]
        )
        with self.assertRaisesRegex(RuntimeError, "function grants"):
            check(
                inventory_connection(
                    revision="0053_upload_job_worker",
                    upload_job_function_overrides={
                        signature: (True, True, False)
                    },
                )
            )

    def test_rejects_unexpected_direct_table_grant(self):
        connection = inventory_connection(
            extra_acl=(acl(EXECUTOR, "TABLE", "public.users", "DELETE"),)
        )
        with self.assertRaisesRegex(
            RuntimeError, "Unexpected direct storage capability ACL"
        ):
            check(connection)

    def test_rejects_grantable_storage_permission(self):
        entry = acl(OWNER, "TABLE", "vervfy_storage.objects", "UPDATE")
        entry.is_grantable = True
        with self.assertRaisesRegex(
            RuntimeError, "Unexpected direct storage capability ACL"
        ):
            check(inventory_connection(extra_acl=(entry,)))

    def test_rejects_unexpected_capability_object_ownership(self):
        extra = SimpleNamespace(
            role_name=OWNER,
            object_type="TABLE",
            object_name="public.users",
        )
        with self.assertRaisesRegex(RuntimeError, "unexpectedly owns"):
            check(inventory_connection(extra_owner=(extra,)))

    def test_rejects_default_acl_for_capability_role(self):
        with self.assertRaisesRegex(RuntimeError, "default ACLs"):
            check(inventory_connection(defaults=(OWNER,)))

    def test_rejects_unexpected_effective_public_relation_privilege(self):
        extra = SimpleNamespace(
            role_name=EXECUTOR,
            object_name="public.users",
            privilege_type="SELECT",
        )
        with self.assertRaisesRegex(RuntimeError, "Unexpected effective storage"):
            check(inventory_connection(extra_effective_relation=(extra,)))

    def test_rejects_unexpected_effective_function_privilege(self):
        extra = SimpleNamespace(
            role_name=WORKER,
            object_name="public.unreviewed_function()",
        )
        with self.assertRaisesRegex(
            RuntimeError, "Unexpected effective storage capability function"
        ):
            check(inventory_connection(extra_effective_function=(extra,)))

    def test_rejects_effective_schema_create(self):
        extra = SimpleNamespace(rolname=OWNER, nspname="public")
        with self.assertRaisesRegex(RuntimeError, "schema CREATE"):
            check(inventory_connection(unsafe_schema=extra))

    def test_rejects_unexpected_effective_column_privilege(self):
        extra = SimpleNamespace(
            role_name=OWNER,
            object_name="public.tracks.title",
            privilege_type="SELECT",
        )
        with self.assertRaisesRegex(RuntimeError, "column privileges"):
            check(inventory_connection(extra_effective_column=(extra,)))

    def test_rejects_effective_sequence_privilege(self):
        extra = SimpleNamespace(
            role_name=OWNER,
            object_name="public.users_id_seq",
            privilege_type="USAGE",
        )
        with self.assertRaisesRegex(RuntimeError, "sequence privileges"):
            check(inventory_connection(extra_effective_sequence=(extra,)))


class QuotaAclInventoryTests(unittest.TestCase):
    def test_accepts_exact_multi_account_inventory_capability(self):
        check(
            inventory_connection(
                revision="0044_b2_multi_account_inventory",
                b2_runtime_api=True,
            )
        )

    def test_accepts_exact_recording_recovery_capability(self):
        check(
            inventory_connection(
                revision="0045_recording_upload_recovery",
                b2_runtime_api=True,
            )
        )

    def test_recording_claim_owner_does_not_get_table_wide_update(self):
        with self.assertRaisesRegex(RuntimeError, "Unexpected direct storage"):
            check(
                inventory_connection(
                    revision="0045_recording_upload_recovery",
                    extra_acl=(
                        acl(
                            OWNER,
                            "TABLE",
                            "vervfy_storage.recording_claims",
                            "UPDATE",
                        ),
                    ),
                    b2_runtime_api=True,
                )
            )

    def test_accepts_exact_disabled_b2_track_runtime_capability(self):
        check(
            inventory_connection(
                revision="0037_b2_track_runtime_api", b2_runtime_api=True
            )
        )

    def test_rejects_any_direct_b2_runtime_table_privilege(self):
        with self.assertRaisesRegex(RuntimeError, "direct table access"):
            check(
                inventory_connection(
                    revision="0037_b2_track_runtime_api",
                    b2_runtime_api=True,
                    runtime_direct_table=True,
                )
            )

    def test_accepts_only_link_ready_track_runtime_execute_at_0038(self):
        check(inventory_connection(
            revision="0038_b2_direct_upload",
            b2_runtime_api=True,
            b2_direct_upload=True,
        ))
        connection = inventory_connection(
            revision="0038_b2_direct_upload",
            b2_runtime_api=True,
            b2_direct_upload=True,
            extra_effective_function=(SimpleNamespace(
                role_name="app_runtime",
                object_name="vervfy_b2.require_enabled_actor()",
            ),),
        )
        with self.assertRaisesRegex(RuntimeError, "Unexpected effective"):
            check(connection)

    def test_quota_owner_permissions_require_exact_reviewed_revision(self):
        entries = tuple(
            acl(OWNER, "TABLE", "vervfy_storage.quota_policy", p)
            for p in ("SELECT", "UPDATE")
        )
        check(
            inventory_connection(
                revision="0034_storage_byte_reservations", extra_acl=entries
            )
        )
        for revision in ("0033_cleanup_claims_disabled", "future_revision"):
            with self.assertRaisesRegex(RuntimeError, "Unexpected direct storage"):
                check(inventory_connection(revision=revision, extra_acl=entries))

    def test_quota_table_extra_privileges_still_fail_closed(self):
        for role, privilege in (
            (OWNER, "DELETE"),
            (EXECUTOR, "SELECT"),
            (WORKER, "UPDATE"),
        ):
            with self.assertRaisesRegex(RuntimeError, "Unexpected direct storage"):
                check(
                    inventory_connection(
                        revision="0034_storage_byte_reservations",
                        extra_acl=(
                            acl(
                                role, "TABLE", "vervfy_storage.quota_policy", privilege
                            ),
                        ),
                    )
                )
