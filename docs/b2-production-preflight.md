# B2 production migration preflight (read-only)

This document prepares a production review; it does not authorize migration,
Render changes, or B2 activation. No production database or Render service was
queried or changed while preparing it.

## Current blockers

- The guarded `scripts/storage_production_migration.py` runner has an explicit
  target of `0034_storage_byte_reservations`. It must not be used to apply
  `0035`–`0037`; its preflight/postflight is for the earlier boundary.
- Revisions `0035`, `0036`, and `0037` are forward-only. The dedicated
  `scripts/storage_production_b2_migration.py` path now supports exactly the
  `0034` to `0037` chain, with read-only preflight, bounded authorization,
  writer-pause confirmation, preservation checks, transactional postflight, and
  rollback on any failed assertion. It has not been run against production. Do
  not improvise by running `alembic upgrade head` or by changing the established
  runner's target.
- The application now has a default-off startup adapter path. It stays closed
  unless the flag is exactly `1`, one valid account is allowlisted, explicit
  B2 credentials and a dedicated signing key are valid, and the database policy
  is enabled. Invalid startup settings leave the adapter absent and Supabase
  playback available.
- `render.yaml` installs the locked B2 SDK dependencies but pins
  `VERVFY_B2_ENABLED=0`; it contains no account allowlist or B2 credentials.
  No environment value or secret was set during this implementation.

## Migration and review order

1. Confirm the intended production project, current Alembic revision (expected
   source boundary `0034_storage_byte_reservations`), server/database identity,
   verified TLS, migration-role attributes, and existing provider and shared
   quota state using an approved read-only connection. Never include a database
   URL, account IDs, or secret values in reports.
2. Review the migration source chain in order:
   `0035_storage_providers` → `0036_b2_disabled` →
   `0037_b2_track_runtime_api`. Verify existing namespace/object rows and
   Supabase references remain unchanged; `0035` retains the Supabase provider
   ceiling, `0036` adds combined quota enforcement, and `0037` adds owner-scoped
   track mapping. All policy rows must remain disabled for this preparation.
3. Verify the grants and quota safeguards below against production read-only
   catalog data. Compare against the isolated PostgreSQL CI tests for revisions
   `0035`–`0037`, RLS, ACL, and concurrent quota admission. CI is not evidence
   that production already has those revisions or grants.
4. Before any future migration apply, separately review the B2 runner and
   recovery plan. Pause and drain all storage writers and cleanup workers;
   capture accepted inventory/quota baselines; apply only in a maintenance
   window; verify postflight and resume writers only after review. Do not use
   downgrade or deletion as rollback.
5. Keep the application B2 flag off throughout migration and postflight. Only
   after a separately authorized release and adapter integration may Render
   canary settings be considered.

## Read-only SQL checks

Run these only using the approved read-only production session. They contain no
write statements. Stop if a query errors, returns an unexpected revision, or
shows missing/extra grants; do not repair grants during preflight.

```sql
BEGIN READ ONLY;

SELECT current_database() AS database_name,
       session_user,
       current_user,
       current_setting('server_version') AS server_version,
       current_setting('transaction_read_only') AS read_only;

SELECT version_num FROM public.alembic_version;

-- Expected only after 0037; enabled must remain false.
SELECT id, bucket, region, endpoint, enabled,
       storage_limit, tenant_limit, daily_limit, monthly_limit,
       tenant_daily_limit, tenant_monthly_limit
FROM vervfy_b2.policy;

-- Check FORCE RLS on each B2 table.
SELECT n.nspname, c.relname, c.relrowsecurity, c.relforcerowsecurity
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='vervfy_b2' AND c.relkind='r'
ORDER BY c.relname;

-- app_runtime must have no direct table privileges on B2 data.
SELECT c.relname,
       has_table_privilege('app_runtime', c.oid, 'SELECT') AS can_select,
       has_table_privilege('app_runtime', c.oid, 'INSERT') AS can_insert,
       has_table_privilege('app_runtime', c.oid, 'UPDATE') AS can_update,
       has_table_privilege('app_runtime', c.oid, 'DELETE') AS can_delete,
       has_table_privilege('app_runtime', c.oid, 'TRUNCATE') AS can_truncate
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='vervfy_b2' AND c.relkind IN ('r','p')
ORDER BY c.relname;

-- Expected: EXECUTE only on the seven operational functions; no direct
-- require_enabled_actor, trigger-guard, or table access.
SELECT p.proname,
       pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments,
       has_function_privilege('app_runtime', p.oid, 'EXECUTE') AS can_execute
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
WHERE n.nspname='vervfy_b2'
ORDER BY p.proname, arguments;

-- Confirm retention and combined-quota triggers exist and are enabled.
SELECT n.nspname, c.relname, t.tgname, t.tgenabled
FROM pg_catalog.pg_trigger t
JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname IN ('vervfy_b2','vervfy_storage')
  AND NOT t.tgisinternal
  AND (t.tgname LIKE '%quota%' OR t.tgname LIKE '%retention%'
       OR t.tgname LIKE '%track_link%')
ORDER BY n.nspname, c.relname, t.tgname;

ROLLBACK;
```

Expected B2 hard ceilings from the migration constraints/default policy are
9,000,000,000 retained bytes globally, 157,286,400 bytes per account,
67,108,864 bytes per object, 250,000,000 daily and 1,000,000,000 monthly
egress bytes globally, and 100,000,000 daily and 500,000,000 monthly egress
bytes per account. Verify actual production values do not exceed these limits.
Also verify `vervfy_storage.quota_policy` still enforces the shared retained
byte ceiling and its tenant ceiling, with provider-aware policy present and
locked down at `0035`.

## Render preparation and rollback

For the API service `vervfy-api`, keep `VERVFY_B2_ENABLED=0` and
`VERVFY_B2_ACCOUNT_ALLOWLIST` empty/unset. Do not add B2 credentials or change
the Render service during this read-only preparation. Keep Supabase variables
and the existing Supabase provider untouched.

Future activation would require a separately reviewed database-policy enable,
production account/quota verification, and approved secret-manager values for
the explicit startup adapter. Only then could a single-account canary be considered with
`VERVFY_B2_ENABLED=1` and an exact `VERVFY_B2_ACCOUNT_ALLOWLIST` value. Offline
purpose remains disabled. No adapter is constructed in the default deployment.

Application rollback is to set `VERVFY_B2_ENABLED=0`, clear the allowlist, and
restart/redeploy the service through the approved Render release process. This
blocks new B2 uploads and lease issuance; it does not reverse forward-only
migrations, delete retained B2 objects, refund quota charges, or immediately
invalidate already-issued short leases. Preserve the ledger and Supabase
references. Database rollback is not supported; stop and use a separately
reviewed forward repair if postflight detects drift.

The guarded runner expects `VERVFY_PRODUCTION_START_REVISION` to be exactly
`0034_storage_byte_reservations`, B2 disabled, and the account allowlist empty.
These are prepared commands only; neither was executed:

```sh
python scripts/storage_production_b2_migration.py check \
  --confirm-project-ref <approved-production-project-ref>
```

The separate future apply command additionally requires an independently
approved 15-minute authorization and explicit writer-pause confirmation:

```sh
python scripts/storage_production_b2_migration.py upgrade \
  --confirm-project-ref <approved-production-project-ref> \
  --authorize-production-migration 0034_storage_byte_reservations..0037_b2_track_runtime_api \
  --authorization-expires-at <UTC-expiry-within-15-minutes> \
  --confirm-storage-writers-paused
```
