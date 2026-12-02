# Guarded storage quota migration from 0040 to 0041

Status: prepared for review, not authorization to execute. This procedure changes the retained per-user quota and installs durable recording claims. It does not rewrite accounts, tracks, playlists, listening events, storage objects, or provider mappings. Run only during a separately authorized maintenance window. Keep the application and upload/cleanup workers stopped until validation is complete.

## Artifacts and boundaries

- Runner: `scripts/storage_quota_migration.py`.
- Source: `0040_atomic_artwork_tombstones`, exactly one installed revision.
- Target: `0041_user_storage_quota`, exactly one local Alembic head.
- Read-only claim triage: `scripts/recording_claim_reconciliation.py`.
- Disposable verification: `tests/test_quota_migration_runner.py`, `tests/test_storage_quota_postgres.py`, and `tests/test_track_listens.py`.

The existing interactive entry point exposes this migration as
`scripts/interactive_b2_migration.py --quota-0041`. Without `--upgrade`, it
performs only the runner's read-only preflight. The guarded apply form is
`scripts/interactive_b2_migration.py --quota-0041 --upgrade`; it requires a
backup file and independently supplied SHA-256, explicit confirmation of a
successful isolated restore, confirmation that all writers are stopped, and a
fresh authorization expiry. The migration password is entered through a
hidden prompt. These commands target the approved production project when an
operator runs them; local automated tests replace the connection and use only
the disposable Unix-socket PostgreSQL fixture.

Use the restricted production migration login, reviewed project/host, port 5432, and TLS certificate validation enforced by `scripts/storage_production_migration.py`. The new runner reuses those checks. It rejects alternate database environment variables and libpq overrides. Never supply credentials on the command line or paste row contents into incident logs.

0041 raises the shared tenant ceiling to at least 1 GiB and the B2 tenant ceiling to 1 GiB. It preserves global storage ceilings, bandwidth limits, provider enablement, namespace identities, cleanup state, and existing retained charges. The shared quota update runs through the lifecycle role because FORCE RLS otherwise silently hides its policy row from the migration login.

The claim table starts empty. Existing successful tracks still use the application's existing duplicate lookup. Claims cover new PostgreSQL library uploads. They match exact content or normalized title/artist with positive durations within two seconds, within the same user. A transaction advisory lock serializes overlapping comparisons before the claim commits. Provider allocation follows that commit.

## Before the maintenance window

1. Review the entire pending change, including the claim-aware application. Preserve an immutable copy and hashes of reviewed migration/runner sources. Do not substitute a different revision during the window.
2. Rehearse the exact guarded transaction against a disposable PostgreSQL database starting at 0040. Require passing account/history/Recap, rollback, quota concurrency, tenant isolation, and ACL checks.
3. Confirm a recoverable database backup and practice restoration into a separate isolated database. A backup is not authorization to overwrite production. Retain independent storage inventories and provider version identifiers; database restore does not rewind object storage.
4. Record configured quota overrides. A lower `VERVFY_USER_QUOTA_MB` continues to restrict application admission. Record B2 enablement and its allowlist without changing them for this migration.
5. Have a claim-aware release ready. An older release bypasses claims and must not regain write access after 0041.
6. Accept the recovery limitation: this release can safely hold uncertain claims, but has no automatic claim release or object adoption operation. If unattended recovery is a release requirement, do not enable uploads until a separately reviewed recovery implementation exists.

## Quiesce and prepare

Set `VERVFY_STORAGE_WRITES_PAUSED=1` in the application and worker environment. Stop incoming traffic, all application processes, upload workers, scheduled ingestion and cleanup processes. Drain database connections and confirm no old processes can restart. A storage pause alone does not stop listen inserts, account edits or account deletion.

The runner checks for remaining `app_runtime` and `storage_cleanup_worker` connections and takes SHARE locks on account/history, storage ledger and B2 tables. This prevents concurrent mutations while fingerprints are compared. Processes using other database logins must also be stopped. Lock timeout or any identity/ACL mismatch aborts the procedure; do not loosen the checks to force it through.

In the migration shell, obtain these values from the approved secret/configuration source:

- `VERVFY_ENVIRONMENT=production`
- `VERVFY_PRODUCTION_START_REVISION=0040_atomic_artwork_tombstones`
- `VERVFY_PRODUCTION_PROJECT_REF`, `VERVFY_PRODUCTION_EXPECTED_DATABASE`, `VERVFY_PRODUCTION_EXPECTED_USER`
- `VERVFY_PRODUCTION_CONNECTION_MODE` (`direct` or reviewed session pooler)
- `VERVFY_PRODUCTION_DATABASE_URL`, `VERVFY_PRODUCTION_CA_FILE`
- `VERVFY_STORAGE_WRITES_PAUSED=1`

Leave `DATABASE_URL`, `MIGRATION_DATABASE_URL`, and all prohibited `PG*` overrides unset. Do not use a transaction pooler. The URL must use the exact reviewed endpoint and migration login with `sslmode=verify-full` and the configured CA path.

## Guarded execution

These commands are templates for the future authorized window. They were not executed against production during preparation.

First run the read-only identity/schema preflight:

```sh
.venv/bin/python scripts/storage_quota_migration.py check \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF"
```

After a fresh explicit authorization, set `MIGRATION_AUTHORIZATION_EXPIRY` to an actual UTC RFC3339 timestamp ending in `Z`, no more than 15 minutes ahead. Then run:

```sh
.venv/bin/python scripts/storage_quota_migration.py upgrade \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF" \
  --authorize-production-migration '0040_atomic_artwork_tombstones..0041_user_storage_quota' \
  --authorization-expires-at "$MIGRATION_AUTHORIZATION_EXPIRY" \
  --confirm-all-writers-stopped
```

Do not use raw `alembic upgrade head`. The runner checks the source revision again under lock, fingerprints complete existing rows, performs the migration and verifies the result inside one transaction. It checks expiry again before commit. A failed check rolls back transactional DDL, policy changes and the Alembic revision together.

## Preservation evidence

The runner compares full-row counts and SHA-256 fingerprints before and after migration for users (including credential fields), tracks, favorites, playlists and membership, provider identities, artist photos, upload jobs, auth sessions and listening events. Tenant tables are read separately using their existing tenant policies. Storage namespaces, objects, cleanup obligations, B2 objects, egress charges and track/artwork mappings are also compared. Only the expected policy changes are permitted. Fingerprints are compared in memory; raw rows and credentials are not logged.

Wrapped is presented as Recap in this codebase. Its source is `track_listens` joined to the user's tracks; it is not a separate materialized Wrapped table. Preservation requires keeping event IDs, user/track ownership, event timestamps and track artist metadata. The disposable test compares the real `server._listening_summary` result at a fixed clock before and after the guarded upgrade, including month/year totals, previous month, top tracks/artists, monthly record and last-played timestamps for two users. Compare production responses at a common cutoff if collecting additional evidence; changing clocks or new listens can legitimately change summaries.

Before resuming traffic, verify revision 0041, claim function grants, forced RLS, unchanged provider policy and cleanup permissions, expected quota ceilings and no new claims created by the migration. Deploy only the claim-aware release. Resume traffic in a controlled window and monitor blocked uploads, quota errors and duplicate requests. Do not use real customer uploads as an unapproved smoke test.

## Recording claim reconciliation

A claim is a durable obligation, not an expiring lease. A crash immediately after claim commit may leave no allocation. A crash later may leave an uploaded object, retained charge, unlinked ready object, or a successfully published track whose response was lost. The current schema does not record the claim's reservation/object ID, provider, attempt token or completion state. Timestamp proximity, matching size, or absence of a track cannot prove that no object was written.

Use `inspect_claims(connection)` only within a read-only transaction on the restricted migration connection:

```python
with engine.connect() as connection, connection.begin():
    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    report = inspect_claims(connection)
```

Construct `engine` through the existing approved target validation; never reuse a production URL in local tests. Reports contain user/content identifiers and must stay in restricted operational records. This helper has no CLI that discovers credentials and performs no network/provider verification.

| Evidence | Interpretation and action |
| --- | --- |
| Same user's track with the claim's content ID | `track-present-needs-verification`. Confirm its storage reference or B2 mapping, ownership, ready state, expected byte count, digest and provider version. A track row alone is not proof of stored bytes. Leave the claim intact; the normal duplicate lookup can return an existing completed track. |
| Track exists only for a different user | `unresolved-held`. Never adopt or expose another tenant's track or object. |
| No matching track, including a crashed attempt | `unresolved-held`. Keep the claim and all retained charges. Determine possible allocations from a separately approved inventory investigation. |
| Metadata duplicate with a different content hash | Needs manual investigation of the same user's matching recording and references; exact-ID triage intentionally does not declare it completed. |
| Missing provider response, verification timeout, missing/partial logs | Completion remains unknown. Do not clear the claim, create a new allocation, switch providers, or refund quota. |

The report always returns `safe_to_release=false`. There is deliberately no clear/retry/refund command in this runbook. Even evidence of a pre-allocation failure is insufficient for this release to execute an automated release, because the claim is not linked to a fenced attempt. A recovery change must explicitly fence old workers, establish the allocation identity and verify/adopt an existing object or prove no allocation; it needs its own review and tests. Provider reads used for investigation may consume billable transfer and must use approved limits. Never delete object versions or decrement retained accounting as part of claim triage.

## Rollback and recovery

**Failure before commit:** leave application processes stopped. A normal exception rolls back the migration transaction. Reconnect with the approved read-only procedure and confirm exact revision 0040, absence of the claim table, original policies and preserved data before retrying. If the result is mixed or unknown, stop and investigate.

**Lost connection during commit:** treat the outcome as unknown. Do not rerun blindly. A new validated connection must establish whether the database is fully at 0040 or fully at 0041. The runner rejects any source other than 0040. If already at 0041, verify postflight invariants and retain the committed state.

**Problem after commit:** stop/keep paused all writers. Keep schema 0041, claims, provider versions and every retained charge. The migration is forward-only; `downgrade()` intentionally raises. Roll back application traffic to maintenance/read-only behavior or a compatible claim-aware release. Never resume an old uploader that ignores claims. Use a reviewed forward fix for schema/application defects.

Do not lower policy ceilings below already retained usage, delete claims, truncate ledgers, delete user tracks/accounts, recreate listening events, or restore a pre-upgrade database over a live system as a rollback shortcut. These actions can lose listening history, permit duplicate billing, or erase accounting for objects written after the backup. Disaster recovery requires separately authorized restoration into an isolated target, reconciliation against retained provider versions, and verification of account/history fingerprints before any cutover.

## Local validation

Run only with explicit synthetic application settings and the existing Unix-socket-only disposable PostgreSQL fixtures:

```sh
env -i PATH="$PATH" DATABASE_URL=sqlite:// \
  VERVFY_SECRET_KEY=isolated-runbook-test REDIS_URL= PYTHONPATH=.:tests \
  .venv/bin/python -m pytest -q \
  tests/test_quota_migration_runner.py tests/test_storage_quota_postgres.py \
  tests/test_staging_migrations.py tests/test_track_listens.py
```

The fixtures create and remove their own temporary clusters. They must not receive a hosted database URL. No production inspection, migration or provider calls are part of local validation.

Preparation validation completed locally: **33 tests and 12 subtests passed** using the command above. This includes successful 0040→0041 execution under the restricted migration owner, complete rollback after an injected postflight failure, rejection and rollback of an injected listening-history mutation, equal Recap responses at a fixed cutoff, and tenant-isolated read-only claim triage. Ruff checks passed for the new Python files. Alembic emitted only its existing `path_separator` deprecation warning. These results do not verify any production state or provider object bytes.
