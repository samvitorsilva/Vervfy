# B2 production migration preflight (read-only)

This document prepares a production review; it does not authorize migration,
Render changes, or B2 activation. No production database or Render service was
queried or changed while preparing it.

## Current blockers

- The guarded `scripts/storage_production_migration.py` runner has an explicit
  target of `0034_storage_byte_reservations`. It must not be used to apply
  `0035`–`0038`; its preflight/postflight is for the earlier boundary.
- The dedicated B2 runner accepts only source revision
  `0037_b2_track_runtime_api`, targets `0038_b2_direct_upload`, and pins
  authorization to that exact edge. It checks the disabled 0037 policy,
  migration-role state, B2 RLS and grants before applying. Keep B2 disabled and
  the account allowlist empty throughout migration and postflight.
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
   source boundary `0037_b2_track_runtime_api`), server/database identity,
   verified TLS, migration-role attributes, and existing provider and shared
   quota state using an approved read-only connection. Never include a database
   URL, account IDs, or secret values in reports.
2. Confirm revisions 0035–0037 and the existing provider/quota protections are
   already installed. Review only `0038_b2_direct_upload` as the pending
   migration. Verify it preserves existing namespace/object rows and Supabase
   references, and adds the direct-upload runtime API with reviewed ownership
   and execute grants. B2 policy must remain disabled.
3. Verify the grants and quota safeguards below against production read-only
   catalog data. Compare against the isolated PostgreSQL tests for the 0037→0038
   upgrade, RLS, ACL, rollback, account isolation, and concurrent quota
   admission. CI is not evidence that production already has those revisions
   or grants.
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

-- Expected only after 0038; enabled must remain false.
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

-- Compare the complete function list and grants with the reviewed 0038 ACL
-- inventory. In particular, link_ready_track(text, uuid) must have the
-- intended owner and runtime EXECUTE grant. No direct guard-function or
-- table access should be added.
SELECT p.proname,
       pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments,
       pg_catalog.pg_get_userbyid(p.proowner) AS owner,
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

The runner requires `VERVFY_PRODUCTION_START_REVISION=0037_b2_track_runtime_api`,
`VERVFY_B2_ENABLED=0`, and an empty `VERVFY_B2_ACCOUNT_ALLOWLIST`. Run the
read-only check first. A future apply requires a separately approved
short-lived authorization and explicit confirmation that storage writers are
paused. These are command templates only; do not run them without the approved
production connection setup and maintenance authorization:

```sh
unset DATABASE_URL MIGRATION_DATABASE_URL PGHOST PGPORT PGDATABASE PGUSER \
  PGPASSWORD PGOPTIONS PGSERVICE PGSERVICEFILE PGSSLMODE PGSSLROOTCERT
export VERVFY_ENVIRONMENT=production
export VERVFY_PRODUCTION_START_REVISION=0037_b2_track_runtime_api
export VERVFY_B2_ENABLED=0
export VERVFY_B2_ACCOUNT_ALLOWLIST=

python scripts/storage_production_b2_migration.py check \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF"
```

After the check passes, arrange the approved writer pause, drain writers and
cleanup claims, and generate the short authorization expiry immediately before
the separately authorized upgrade:

```sh
MIGRATION_AUTH_EXPIRY="$(date -u -d '+10 minutes' '+%Y-%m-%dT%H:%M:%SZ')"
python scripts/storage_production_b2_migration.py upgrade \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF" \
  --authorize-production-migration 0037_b2_track_runtime_api..0038_b2_direct_upload \
  --authorization-expires-at "$MIGRATION_AUTH_EXPIRY" \
  --confirm-storage-writers-paused
```

## Local verification commands

Run these from the repository root. They use a disposable local PostgreSQL
cluster where applicable; they do not read production connection variables.
The PostgreSQL tests need `initdb`, `pg_ctl`, and permission to create a local
Unix socket. The rollback case forces a postflight failure, checks that the
transaction returned to its starting revision, then confirms a successful
upgrade. The concurrent quota and account-scoping tests exercise the B2
PostgreSQL fixture that upgrades from 0037 to 0038.

```sh
env -i PATH="$PATH" HOME=/tmp DATABASE_URL=sqlite:// \
  VERVFY_SECRET_KEY=isolated-test REDIS_URL= \
  timeout 90 /home/sam/vervfy-latest/.venv/bin/python -m pytest -q \
  tests/test_b2_production_migration_runner.py::B2ProductionMigrationPostgresTests::test_guarded_upgrade_preserves_state_and_keeps_b2_disabled

env -i PATH="$PATH" HOME=/tmp DATABASE_URL=sqlite:// \
  VERVFY_SECRET_KEY=isolated-test REDIS_URL= \
  timeout 90 /home/sam/vervfy-latest/.venv/bin/python -m pytest -q \
  tests/test_b2_storage.py::B2PostgresTests::test_03_concurrent_accounts_cannot_oversubscribe

env -i PATH="$PATH" HOME=/tmp DATABASE_URL=sqlite:// \
  VERVFY_SECRET_KEY=isolated-test REDIS_URL= \
  timeout 90 /home/sam/vervfy-latest/.venv/bin/python -m pytest -q \
  tests/test_b2_storage.py::B2PostgresTests::test_04a_inventory_reconciliation_is_account_scoped \
  tests/test_b2_storage.py::B2PostgresTests::test_04b_track_object_mapping_is_owner_scoped_and_append_only \
  tests/test_sql_idor_isolation.py
```

The forced rollback test exercises the guarded 0037→0038 runner path. Do not
treat local tests as production authorization.

## Manual commit, deployment, and database-upgrade handoff

These steps are for the repository owner to perform. They do not authorize
production activation. Before staging, inspect the complete diff and run the
local checks above. Stage the B2 work explicitly, including the new migration;
review the staged patch before creating a local commit:

```sh
git add alembic/versions/0038_b2_direct_upload.py \
  b2_storage.py docs/b2-production-preflight.md library.py \
  scripts/storage_production_b2_migration.py \
  scripts/storage_production_migration.py server.py \
  storage_internal_acl.py storage_namespace.py \
  tests/test_b2_application_integration.py \
  tests/test_b2_production_migration_runner.py \
  tests/test_staging_migrations.py tests/test_storage_acl_inventory.py
git diff --cached --check
git diff --cached --stat
git diff --cached
git commit -m "Add guarded B2 direct uploads"
```

Before pushing, turn off Render auto-deploy for the API service. Then push the
reviewed branch so its commit is available to Render:

```sh
git push origin "$(git branch --show-current)"
```

For a manual CLI deploy, authenticate as the owner, list services to identify
the `vervfy-api` service ID, then deploy the just-pushed commit and wait for the
result:

```sh
render services
read -r -p "Render service ID for vervfy-api: " RENDER_SERVICE_ID
render deploys create "$RENDER_SERVICE_ID" --commit "$(git rev-parse HEAD)" --wait
```

The Render Dashboard's Deploys page can also deploy the specific commit
manually. Confirm the build installs both hashed requirements lockfiles, keep
`VERVFY_B2_ENABLED=0`, and leave
`VERVFY_B2_ACCOUNT_ALLOWLIST` empty/unset. Do not add B2 credentials or the
playback signing key. After deploy, confirm `/healthz` and review sanitized
startup logs for B2 disabled and the expected Supabase verified/degraded state.
Do not enable offline playback.

For the database upgrade, use the reviewed checkout and the approved restricted
migration connection setup. Supply `VERVFY_PRODUCTION_START_REVISION` as
`0037_b2_track_runtime_api`, the approved project/database/user/connection
settings (including `VERVFY_ENVIRONMENT=production`, the expected database
`postgres`, the restricted migration login, and approved direct or Session
Pooler mode), `VERVFY_PRODUCTION_DATABASE_URL`, and the verified CA file
through the operator's protected environment. Do not set `DATABASE_URL`,
`MIGRATION_DATABASE_URL`, or libpq `PG*` overrides for the runner. Keep B2 off
and the allowlist empty. Run the read-only `check` command above; stop on any
warning, mismatch, or failed assertion. For the separately authorized apply,
pause and drain writers and cleanup claims, set an expiry within 15 minutes,
and run the guarded `upgrade` command. Confirm revision 0038, unchanged storage
and Supabase references, and the disabled B2 policy before resuming writers.
On any failure, rely on the runner's transaction rollback to 0037; do not use
Alembic downgrade or delete retained objects.
