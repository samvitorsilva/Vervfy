"""Managed lifecycle for opt-in account-deletion storage processors.

Both processors are disabled unless explicitly enabled. All enabled workers are
fully configured before any thread starts; shutdown signals and joins threads
before disposing their database/provider resources.
"""
from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger("vervfy.account_deletion_runtime")


class AccountDeletionRuntime:
    def __init__(self):
        self._workers = []
        self._threads = []
        self._started = False

    def _build(self):
        resources = []
        for flag in (
            "VERVFY_B2_DELETION_WORKER_ENABLED",
            "VERVFY_PHYSICAL_STORAGE_CLEANUP",
        ):
            value = os.environ.get(flag, "0").strip()
            if value not in {"0", "1"}:
                raise RuntimeError(f"{flag} must be exactly 0 or 1")
        preflight = os.environ.get("VERVFY_B2_DELETION_DB_PREFLIGHT", "0").strip()
        if preflight not in {"0", "1"}:
            raise RuntimeError("VERVFY_B2_DELETION_DB_PREFLIGHT must be exactly 0 or 1")
        try:
            storage_preflight = os.environ.get(
                "VERVFY_STORAGE_CLEANUP_PREFLIGHT", "0"
            ).strip()
            if storage_preflight not in {"0", "1"}:
                raise RuntimeError(
                    "VERVFY_STORAGE_CLEANUP_PREFLIGHT must be exactly 0 or 1"
                )
        except Exception as exc:
            log.warning(
                "Supabase cleanup preflight failed stage: "
                "storage_preflight_configuration (%s)",
                type(exc).__name__,
            )
            print(
                "Supabase cleanup preflight failed stage: "
                f"storage_preflight_configuration ({type(exc).__name__})",
                flush=True,
            )
            raise
        try:
            if storage_preflight == "1":
                print(
                    "Supabase cleanup read-only preflight: starting; deletion flag must remain 0",
                    flush=True,
                )
                try:
                    try:
                        from scripts.storage_cleanup_worker import preflight_configuration
                    except Exception as import_exc:  # noqa: BLE001 - avoid leaking configuration
                        raise RuntimeError(
                            "Supabase cleanup preflight stage failed: "
                            + "storage_worker_module_import (" + type(import_exc).__name__ + ")"
                        ) from None

                    result = preflight_configuration()
                except Exception as exc:  # noqa: BLE001 - never log credentials or connection details
                    log.warning(
                        "Supabase cleanup read-only preflight FAILED (%s)",
                        type(exc).__name__,
                    )
                    stage_reported = False
                    stage_prefix = "Supabase cleanup preflight stage failed: "
                    if type(exc) is RuntimeError and str(exc).startswith(stage_prefix):
                        detail = str(exc)[len(stage_prefix):]
                        allowed_stages = {
                            "storage_worker_module_import",
                            "safety_configuration",
                            "environment_configuration",
                            "project_api_key_configuration",
                            "auth_identity_configuration",
                            "auth_account_configuration",
                            "storage_module_setup",
                            "database_environment_configuration",
                            "database_configuration",
                            "storage_binding",
                            "database_engine",
                            "database_connection",
                            "database_identity",
                            "cleanup_gate",
                            "storage_permissions",
                            "auth_adapter_setup",
                            "auth_token_validation",
                            "resource_cleanup",
                        }
                        stage, separator, error_type = detail.partition(" (")
                        if separator and stage in allowed_stages and error_type.endswith(")"):
                            safe_type = error_type[:-1]
                            if safe_type.isascii() and safe_type.isidentifier():
                                log.warning("Supabase cleanup preflight failed stage: %s (%s)", stage, safe_type)
                                print(f"Supabase cleanup preflight failed stage: {stage} ({safe_type})", flush=True)
                                stage_reported = True
                    safe_prefix = "Supabase Storage permission checks failed: "
                    if (
                        type(exc) is RuntimeError
                        and str(exc).startswith(safe_prefix)
                    ):
                        log.warning(
                            "Supabase cleanup preflight failed stage: "
                            "storage_permissions (RuntimeError)"
                        )
                        print(
                            "Supabase cleanup preflight failed stage: "
                            "storage_permissions (RuntimeError)",
                            flush=True,
                        )
                        stage_reported = True
                        safe_checks = str(exc)[len(safe_prefix):]
                        allowed = {
                            "authenticated_storage_usage",
                            "authenticated_objects_select",
                            "authenticated_objects_delete",
                            "rls_enabled",
                            "scoped_select_policy",
                            "scoped_delete_policy",
                            "scoped_restrictive_policy",
                            "authenticated_helper_execute",
                            "auth_hook_execute",
                            "unknown",
                        }
                        names = safe_checks.split(",")
                        if names and all(name in allowed for name in names):
                            log.warning(
                                "Supabase cleanup preflight failed checks: %s",
                                ",".join(names),
                            )
                            print(
                                "Supabase cleanup preflight failed checks: "
                                + ",".join(names),
                                flush=True,
                            )
                    if not stage_reported:
                        log.warning(
                            "Supabase cleanup preflight failed stage: "
                            "preflight_unclassified (%s)",
                            type(exc).__name__,
                        )
                        print(
                            "Supabase cleanup preflight failed stage: "
                            f"preflight_unclassified ({type(exc).__name__})",
                            flush=True,
                        )
                    print(
                        f"Supabase cleanup read-only preflight: FAILED ({type(exc).__name__})",
                        flush=True,
                    )
                else:
                    log.info("Supabase cleanup read-only preflight passed")
                    print(
                        "Supabase cleanup read-only preflight: VERIFIED database identity, gate OFF, Storage policies, and Auth identity",
                        flush=True,
                    )
            else:
                print(
                    "Supabase cleanup read-only preflight: skipped (flag is 0)",
                    flush=True,
                )
            if preflight == "1":
                print("B2 deletion startup preflight: starting (database identity and B2 authorization only)", flush=True)
                from b2_deletion_worker import check_database_connection, check_b2_credentials

                preflight_errors = []
                try:
                    check_database_connection()
                except Exception as exc:  # noqa: BLE001 - never log connection details
                    preflight_errors.append("database")
                    print(
                        f"B2 deletion database preflight: FAILED ({type(exc).__name__})",
                        flush=True,
                    )
                else:
                    print(
                        "B2 deletion database preflight: VERIFIED dedicated role and postgres database",
                        flush=True,
                    )
                print("B2 deletion credential preflight: starting (authorization only; no object access)", flush=True)
                try:
                    check_b2_credentials()
                except Exception as exc:  # noqa: BLE001 - errors are sanitized static diagnostics
                    preflight_errors.append("credentials")
                    detail = str(exc) if type(exc).__name__ == "WorkerConfigurationError" else type(exc).__name__
                    print(
                        f"B2 deletion credential preflight: FAILED ({detail})",
                        flush=True,
                    )
                else:
                    print(
                        "B2 deletion credential preflight: VERIFIED exact bucket, media/ prefix, listFiles and deleteFiles",
                        flush=True,
                    )
                if preflight_errors and os.environ.get("VERVFY_B2_DELETION_WORKER_ENABLED", "0").strip() == "1":
                    raise RuntimeError(
                        "B2 deletion startup preflight failed; worker will not start"
                    )
            else:
                print("B2 deletion database preflight: skipped (flag is 0); no database checks were run", flush=True)

            worker_enabled = os.environ.get("VERVFY_B2_DELETION_WORKER_ENABLED", "0").strip()
            print(f"B2 deletion worker effective startup flag: {worker_enabled}", flush=True)
            if worker_enabled == "1":
                print("B2 deletion worker: constructing worker resources", flush=True)
                from b2_deletion_worker import WorkerDisabled, build_worker

                try:
                    worker, engine, client, config = build_worker()
                except WorkerDisabled:
                    raise RuntimeError("B2 deletion worker enable flag changed during startup")
                resources.append({
                    "kind": "b2",
                    "worker": worker,
                    "engine": engine,
                    "client": client,
                    "poll_seconds": config.poll_seconds,
                    "stop": threading.Event(),
                })
                print("B2 deletion worker: resources constructed; processor will start", flush=True)
            else:
                print("B2 deletion worker: disabled by effective startup flag", flush=True)

            if os.environ.get("VERVFY_PHYSICAL_STORAGE_CLEANUP", "0").strip() == "1":
                from scripts.storage_cleanup_worker import build_worker

                worker, engine, poll_seconds = build_worker()
                resources.append({
                    "kind": "supabase",
                    "worker": worker,
                    "engine": engine,
                    "client": None,
                    "poll_seconds": poll_seconds,
                    "stop": threading.Event(),
                })
            return resources
        except BaseException:
            self._dispose(resources)
            raise

    @staticmethod
    def _dispose(resources):
        for resource in reversed(resources):
            try:
                resource["engine"].dispose()
            except Exception:
                log.warning("%s cleanup worker database disposal failed", resource["kind"])
            client = resource.get("client")
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    log.warning("%s cleanup worker provider close failed", resource["kind"])

    @staticmethod
    def _run_supabase(resource):
        stop = resource["stop"]
        worker = resource["worker"]
        poll_seconds = resource["poll_seconds"]
        first_successful_poll = True
        while not stop.is_set():
            try:
                processed = worker.run_once()
                if first_successful_poll:
                    log.info("Supabase storage cleanup worker database poll succeeded")
                    first_successful_poll = False
                if processed:
                    log.info("Supabase storage cleanup worker processed an item")
            except Exception as exc:
                log.warning(
                    "Supabase storage cleanup iteration failed (%s)",
                    type(exc).__name__,
                )
            stop.wait(poll_seconds)

    def start(self):
        if self._started:
            raise RuntimeError("Account-deletion runtime was already started")
        resources = self._build()
        threads = []
        for resource in resources:
            target = (
                resource["worker"].run_forever
                if resource["kind"] == "b2"
                else lambda r=resource: self._run_supabase(r)
            )
            args = (
                (resource["poll_seconds"], resource["stop"])
                if resource["kind"] == "b2"
                else ()
            )
            threads.append(threading.Thread(
                target=target,
                args=args,
                name=f"vervfy-{resource['kind']}-deletion",
                daemon=True,
            ))

        # No thread starts until every enabled worker and its credentials have
        # passed construction/validation.
        self._workers = resources
        self._threads = threads
        try:
            for thread in self._threads:
                thread.start()
        except BaseException:
            for resource in self._workers:
                resource["stop"].set()
            for thread in self._threads:
                if thread.is_alive():
                    thread.join(timeout=15)
            if all(not thread.is_alive() for thread in self._threads):
                self._dispose(self._workers)
            self._workers = []
            self._threads = []
            raise
        self._started = True
        if not resources:
            print("Account-deletion storage processors remain disabled", flush=True)
        else:
            kinds = ",".join(resource["kind"] for resource in resources)
            print(f"Account-deletion storage processors started: {kinds}", flush=True)

    def stop(self):
        if not self._started:
            return
        for resource in self._workers:
            resource["stop"].set()
        for thread in self._threads:
            thread.join(timeout=15)
        alive = [thread.name for thread in self._threads if thread.is_alive()]
        if alive:
            # Never dispose a resource that a still-running worker may be using.
            log.error(
                "Account-deletion workers exceeded shutdown deadline; resources retained until process exit"
            )
        else:
            self._dispose(self._workers)
        self._workers = []
        self._threads = []
        self._started = False
