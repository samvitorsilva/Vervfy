# B2 artwork 0039 release runbook

Status: **prepared, not activated**. This runbook describes the guarded 0038→0039
schema release and application validation. No production database, Render
service, B2 bucket, or Supabase project was accessed or changed while preparing
it. Keep `VERVFY_B2_ARTWORK_ENABLED=0` until every validation gate passes and a
separate artwork activation is approved.

## Scope and invariants

- The dedicated runner accepts exactly `0038_b2_direct_upload` →
  `0039_b2_artwork_mappings`. Do not use the older 0034 storage runner for this
  edge.
- B2 must be disabled (`VERVFY_B2_ENABLED=0`), its account allowlist empty, and
  the 0038 database policy disabled throughout migration and postflight. Pause
  and drain upload, lifecycle, and cleanup writers first. If B2 audio is
  currently active, schedule the brief B2 audio interruption and restore its
  exact prior settings only after postflight. Supabase audio remains available.
- `render.yaml` keeps B2 disabled. Preserve the existing Supabase configuration,
  files, objects, and provider bindings. This release must not modify them.
- 0039 adds a private append-only artwork mapping and allows image MIME types in
  the B2 object ledger. It shares retained-storage and egress quotas with B2
  audio. Every attempted allocation, including failed or ambiguous uploads,
  remains charged. There is no physical deletion, quota refund, or downgrade.
- Replacements append a new revision. The prior ready revision stays visible
  until the replacement is verified ready; then the newer revision is shown.
  Removing artwork appends a null-object tombstone that hides prior revisions.
  Neither action deletes B2 bytes or releases quota. Failed replacement attempts
  leave the last ready image visible.
- Artwork bytes are normalized to WebP. API display remains authenticated and
  same-origin (`/api/tracks/{id}/cover`); browser cache entries are private,
  account-scoped, quota-bounded, and invalidated after save, remove, or embedded
  cover recovery. Embedded-art extraction from B2 audio charges full read
  egress. Supabase remains the fallback when B2 is unavailable and its managed
  storage path is configured.

## Release order

1. Review the final application source and migration together. Confirm the
   artwork flag is default-off and remains `0`; confirm the B2 audio startup
   default/allowlist remain unchanged. Verify Supabase code and settings have
   not been altered.
2. Before the maintenance window, take a provider-managed backup/snapshot and
   a separate encrypted custom-format database dump. Verify the dump with
   `pg_restore --list`, record its checksum, and confirm a recent restore
   rehearsal. Preserve existing B2 object versions and the Supabase bucket;
   this migration does not copy, replace, or delete either provider's objects.
3. On an isolated PostgreSQL database, run the 0038→0039 guarded-upgrade tests,
   replacement/tombstone tests, quota contention and tenant-isolation tests,
   backend upload/read/recovery tests, and browser private-cache tests. Use a
   production-sized clone for lock timing as described below.
4. During a separately approved maintenance window, establish project/database
   identity and TLS through the approved connection, confirm the exact current
   revision is 0038, and use the runner's read-only `check`. Stop on any
   unexpected policy, role, ACL, quota, provider binding, inventory, writer, or
   cleanup state.
5. Pause all storage writers and background upload/cleanup workers. Set
   `VERVFY_STORAGE_WRITES_PAUSED=1` on every API instance, wait for the setting
   to take effect, stop/drain worker processes, and verify no upload or cleanup
   claims remain. The migration runner independently checks active writer
   transactions and claimed cleanup jobs. Keep B2 disabled and the B2 allowlist
   empty. Apply exactly 0038→0039 through the guarded runner.
6. Require the runner's transactional postflight to pass before resuming
   workers. Then run the read-only checks below and verify revision 0039, policy
   disabled, exact quotas, RLS/FORCE RLS, function ACLs (including
   `reset_track_artwork`), immutable triggers, and unchanged Supabase bindings
   and shared quota. Stop on any mismatch; preserve the dump and logs.
7. Deploy compatible application code with B2 audio settings restored to their
   exact pre-migration values if audio was previously enabled. Keep
   `VERVFY_STORAGE_WRITES_PAUSED=0` only after checks pass, and keep
   `VERVFY_B2_ARTWORK_ENABLED=0`. Check Supabase audio playback and fallback,
   B2 audio playback if previously enabled, authenticated artwork route
   behavior, and private cache invalidation using isolated test accounts.
8. Validate artwork separately with a private isolated bucket and disposable
   accounts: upload, authenticated display, replacement, tombstone removal,
   embedded-cover recovery, cross-device reload, cache invalidation, object
   version/checksum, quota accounting, cross-account denial, quota exhaustion,
   and timeout/failure handling. Only after all checks pass may a separately
   approved artwork canary be considered.

## Migration lock measurement

0039 replaces the existing B2 `objects` content-type CHECK constraint. Dropping
and recreating a validated CHECK uses a strong table lock and validates existing
rows while the migration transaction is open. The guarded runner pauses writers
but cannot prevent read requests from queuing behind that lock. The 0039
`artwork_objects` table is new and empty; its creation is not the expected
large-table cost.

Measure on a production-sized, isolated clone with matching PostgreSQL major
version, row count, indexes, storage layout, and representative concurrent read
load. Record object row count, database version, start/end timestamps, elapsed
constraint replacement time, peak lock wait, blocked reader duration, and total
migration time. Query `pg_stat_activity`/`pg_locks` from a separate observer
session during the run. Repeat at least twice under realistic load; take the
largest duration plus an agreed safety margin into the maintenance plan. Do not
probe or benchmark production as part of this release preparation. The current
workspace has no disposable PostgreSQL test cluster available, so no lock time
is claimed here. Stop if the measured lock duration does not fit the approved
window.

For a low-memory synthetic run of the complete guarded upgrade, use the opt-in
test below. It seeds ledger rows only (no audio payloads), spreads their 1 KiB
accounted sizes across 1,000 synthetic owners, disables the quota accounting
trigger only during the bulk fixture insert, then restores it before the guarded
0038→0039 preflight and migration. It reports the elapsed constraint replacement
pair and total guarded upgrade time. The pair timing ends after the second
`ALTER TABLE`; the lock remains held until the guarded migration transaction
commits, so total upgrade time is a conservative lock-window upper bound.

Choose at least 1.2× the known ledger row count for growth headroom, within the
test's 500,000 row cap. If the known ledger is larger, this benchmark cannot
represent it; do not lower the estimate to fit. The synthetic table has no
production indexes or concurrent reader load, so treat it as a local smoke
benchmark, not a final maintenance-window estimate.

```sh
cd /home/sam/vervfy-supabase-degraded
env -i PATH="$PATH" HOME=/tmp \
  DATABASE_URL=sqlite:// \
  VERVFY_ENVIRONMENT=development \
  VERVFY_SECRET_KEY=isolated-artwork-benchmark \
  REDIS_URL= \
  VERVFY_B2_ENABLED=0 \
  VERVFY_B2_ACCOUNT_ALLOWLIST= \
  VERVFY_B2_BENCHMARK_ROWS=100000 \
  timeout --signal=TERM --kill-after=10s 300s \
  /home/sam/vervfy-latest/.venv/bin/python -m pytest -vv -s -ra \
  tests/test_b2_artwork_lock_benchmark.py::B2ArtworkLockBenchmarkTests::test_full_guarded_migration_with_synthetic_ledger
```

On a machine with very little memory, start at 50,000 rows. Increase only after
checking available memory and temporary disk space. Do not run the 500,000 row
maximum merely because the test permits it.

For a local fixture, time only the schema operation with a monotonic timer and
populate the fixture to the observed production ledger row count before calling
it representative. A tiny unit fixture proves correctness but does not measure
production lock duration. The migration operation to isolate is:

```sql
BEGIN;
ALTER TABLE vervfy_b2.objects DROP CONSTRAINT objects_content_type_check;
ALTER TABLE vervfy_b2.objects ADD CONSTRAINT b2_object_content_type
  CHECK (content_type IN (
    'audio/mpeg','audio/mp4','audio/flac','audio/ogg','audio/wav',
    'audio/x-wav','audio/aac','image/jpeg','image/png','image/webp','image/avif'
  ));
ROLLBACK;
```

Run that only on the isolated clone. Since both statements occur in one
transaction, the lock remains held through transaction end. The exact migration
test and its timing are additional correctness evidence, not a substitute for
the production-sized clone measurement.

## Read-only production checks

Use only an approved read-only connection. Never place a database URL, account
ID, or secret in a report. Stop if any value differs from the reviewed
expectation; do not repair production during preflight.

```sql
BEGIN READ ONLY;

SELECT current_database() AS database_name, session_user, current_user,
       current_setting('server_version') AS server_version,
       current_setting('transaction_read_only') AS read_only;
SELECT version_num FROM public.alembic_version;

-- After 0039, enabled stays false and limits must not exceed these hard caps.
SELECT id, bucket, region, endpoint, enabled, storage_limit, tenant_limit,
       daily_limit, monthly_limit, tenant_daily_limit, tenant_monthly_limit
FROM vervfy_b2.policy;

-- All B2 tables must have RLS and FORCE RLS.
SELECT n.nspname, c.relname, c.relrowsecurity, c.relforcerowsecurity
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='vervfy_b2' AND c.relkind='r'
ORDER BY c.relname;

-- app_runtime must have no direct B2 table access.
SELECT c.relname,
       has_table_privilege('app_runtime',c.oid,'SELECT') AS can_select,
       has_table_privilege('app_runtime',c.oid,'INSERT') AS can_insert,
       has_table_privilege('app_runtime',c.oid,'UPDATE') AS can_update,
       has_table_privilege('app_runtime',c.oid,'DELETE') AS can_delete,
       has_table_privilege('app_runtime',c.oid,'TRUNCATE') AS can_truncate
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='vervfy_b2' AND c.relkind IN ('r','p')
ORDER BY c.relname;

-- Check complete procedure owners/grants, including reset_track_artwork.
SELECT p.proname,
       pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments,
       pg_catalog.pg_get_userbyid(p.proowner) AS owner,
       has_function_privilege('app_runtime',p.oid,'EXECUTE') AS can_execute
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
WHERE n.nspname='vervfy_b2'
ORDER BY p.proname, arguments;

-- Confirm quota, retention, and track-link guards remain enabled.
SELECT n.nspname,c.relname,t.tgname,t.tgenabled
FROM pg_catalog.pg_trigger t
JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname IN ('vervfy_b2','vervfy_storage')
  AND NOT t.tgisinternal
  AND (t.tgname LIKE '%quota%' OR t.tgname LIKE '%retention%'
       OR t.tgname LIKE '%track_link%' OR t.tgname LIKE '%artwork%')
ORDER BY n.nspname,c.relname,t.tgname;

ROLLBACK;
```

Hard ceilings are 9,000,000,000 retained B2 bytes globally, 157,286,400 per
account, 67,108,864 per object, 250,000,000 daily and 1,000,000,000 monthly
egress bytes globally, and 100,000,000 daily and 500,000,000 monthly egress
bytes per account. Verify actual values do not exceed these caps and that the
shared provider-aware `vervfy_storage` quota policy and Supabase bindings remain
unchanged.

## Guarded migration command templates

These are prepared templates only; none were executed. Supply connection and
backup credentials from the approved secret manager in the local shell without
printing them. The migration runner insists on the exact project, restricted
migration role, current 0038 revision, verified TLS and CA bundle. It performs
its own preflight and transactional postflight. The template keeps both B2 and
artwork disabled.

### Backup before maintenance

Use a restricted password file (mode 0600) and trusted CA file. This uses a
libpq connection with no password in argv or shell history. Save the dump to an
encrypted, access-controlled location and verify the restore rehearsal before
continuing.

```sh
set -euo pipefail
umask 077
: "${VERVFY_BACKUP_DB_HOST:?set approved database host}"
: "${VERVFY_BACKUP_DB_USER:?set approved read/backup user}"
: "${VERVFY_BACKUP_PGPASSFILE:?set protected pgpass file path}"
: "${VERVFY_PRODUCTION_CA_FILE:?set verified CA bundle path}"
backup_dir="${VERVFY_BACKUP_DIR:?set encrypted backup destination}"
mkdir -p "$backup_dir"
export PGPASSFILE="$VERVFY_BACKUP_PGPASSFILE"
export PGSSLMODE=verify-full
export PGSSLROOTCERT="$VERVFY_PRODUCTION_CA_FILE"
pg_dump --host="$VERVFY_BACKUP_DB_HOST" --port=5432 \
  --username="$VERVFY_BACKUP_DB_USER" --dbname=postgres \
  --format=custom --no-owner --no-acl \
  --file="$backup_dir/pre-0039.dump"
pg_restore --list "$backup_dir/pre-0039.dump" >/dev/null
sha256sum "$backup_dir/pre-0039.dump" > "$backup_dir/pre-0039.dump.sha256"
```

Before pause, record B2 audio enablement/allowlist securely so it can be
restored exactly. Pause the API storage writes and stop every upload/cleanup
worker using the approved service controls. The app environment setting is
`VERVFY_STORAGE_WRITES_PAUSED=1`; wait until all instances report it, then drain
in-flight work and cleanup claims. Do not pause user reads longer than needed.

### Read-only preflight and guarded apply

```sh
unset DATABASE_URL MIGRATION_DATABASE_URL PGHOST PGPORT PGDATABASE PGUSER \
  PGPASSWORD PGOPTIONS PGSERVICE PGSERVICEFILE PGSSLMODE PGSSLROOTCERT
export VERVFY_ENVIRONMENT=production
export VERVFY_PRODUCTION_PROJECT_REF=llxmskxxchpmeavorusj
export VERVFY_PRODUCTION_EXPECTED_DATABASE=postgres
export VERVFY_PRODUCTION_EXPECTED_USER=vervfy_prod_migrator
export VERVFY_PRODUCTION_CONNECTION_MODE=direct
export VERVFY_PRODUCTION_CA_FILE=/secure/path/to/verified-ca.pem
export VERVFY_PRODUCTION_DATABASE_URL='postgresql+psycopg://vervfy_prod_migrator:REDACTED@db.llxmskxxchpmeavorusj.supabase.co:5432/postgres?sslmode=verify-full&sslrootcert=/secure/path/to/verified-ca.pem'
export VERVFY_PRODUCTION_START_REVISION=0038_b2_direct_upload
export VERVFY_B2_ENABLED=0
export VERVFY_B2_ACCOUNT_ALLOWLIST=
export VERVFY_B2_ARTWORK_ENABLED=0

python3 scripts/storage_production_b2_migration.py check \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF"
```

The sample URL contains a placeholder password. Populate it only in the
approved local secret environment, never in shell history, logs, or a report.
After the check passes, backup verification, writer drain, and lock-window
approval:

```sh
MIGRATION_AUTH_EXPIRY="$(date -u -d '+10 minutes' '+%Y-%m-%dT%H:%M:%SZ')"
python3 scripts/storage_production_b2_migration.py upgrade \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF" \
  --authorize-production-migration 0038_b2_direct_upload..0039_b2_artwork_mappings \
  --authorization-expires-at "$MIGRATION_AUTH_EXPIRY" \
  --confirm-storage-writers-paused
```

The runner checks the revision and safe 0038 policy, pauses/writer state,
snapshots existing storage rows and quota, applies exactly one migration in a
transaction, verifies 0039 ACL/RLS/quota/triggers and preserved Supabase state,
and rolls the transaction back if postflight fails. A successful run prints the
0039 completion message while policy remains disabled.

### Read-only postflight and deployment

After the runner succeeds, re-use the protected pgpass and TLS variables for
read-only SQL from the prior section. Confirm the revision is exactly
`0039_b2_artwork_mappings`, policy remains disabled, all B2 tables have RLS and
FORCE RLS, app_runtime has no B2 table access, `reset_track_artwork` ownership
and EXECUTE grants match the allowlist, and storage bindings/quota remain
unchanged. Resume workers only after this check.

```sh
export PGPASSFILE="$VERVFY_BACKUP_PGPASSFILE"
export PGSSLMODE=verify-full
export PGSSLROOTCERT="$VERVFY_PRODUCTION_CA_FILE"
psql --no-psqlrc --set=ON_ERROR_STOP=1 \
  --host="db.$VERVFY_PRODUCTION_PROJECT_REF.supabase.co" --port=5432 \
  --username=vervfy_prod_migrator --dbname=postgres <<'SQL'
BEGIN READ ONLY;
SET LOCAL ROLE vervfy_storage_lifecycle_owner;
SELECT version_num FROM public.alembic_version;
SELECT enabled,storage_limit,tenant_limit,daily_limit,monthly_limit,
       tenant_daily_limit,tenant_monthly_limit
FROM vervfy_b2.policy WHERE id=1;
SELECT relname,relrowsecurity,relforcerowsecurity
FROM pg_catalog.pg_class
WHERE oid IN (
  'vervfy_b2.policy'::regclass,'vervfy_b2.objects'::regclass,
  'vervfy_b2.egress'::regclass,'vervfy_b2.track_objects'::regclass,
  'vervfy_b2.artwork_objects'::regclass
)
ORDER BY relname;
SELECT p.proname,pg_catalog.pg_get_function_identity_arguments(p.oid),
       pg_catalog.pg_get_userbyid(p.proowner) AS owner,
       has_function_privilege('app_runtime',p.oid,'EXECUTE') AS runtime_execute,
       has_function_privilege('vervfy_prod_migrator',p.oid,'EXECUTE') AS migrator_execute
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
WHERE n.nspname='vervfy_b2'
  AND p.proname IN ('reserve_track_artwork','get_track_artwork',
                    'reset_track_artwork','guard_artwork_link')
ORDER BY p.proname;
SELECT count(*) FILTER(WHERE provider_id<>'supabase') AS non_supabase_bindings
FROM vervfy_storage.namespaces;
RESET ROLE;
ROLLBACK;
SQL
```

Compare output with the 0039 invariants and the runner's passed postflight; this
query is a second read-only check, not a repair command.

Deploy the reviewed compatible release through the approved Render release
controls with `VERVFY_B2_ARTWORK_ENABLED=0` explicitly set. Keep the previous
B2 audio values if audio was enabled. Keep write pause enabled during the
deployment; after health checks and Supabase/B2-audio playback checks pass, set
`VERVFY_STORAGE_WRITES_PAUSED=0`, restart workers, and verify uploads/cleanup
resume. Do not enable the B2 artwork policy or account allowlist in this release.

## Rollback and activation boundary

Application rollback is to set `VERVFY_B2_ARTWORK_ENABLED=0` and restart the
service through the approved release process. Preserve 0039, every retained
object, mapping and quota charge. If B2 audio was enabled before the migration,
keep its exact prior audio settings; disable only artwork. Supabase data and
provider settings stay untouched. A committed schema migration is forward-only;
do not downgrade, delete objects, or refund retained bytes. Stop rollout and
prepare a reviewed forward repair if postflight detects drift.

If application health or playback checks fail, keep `VERVFY_STORAGE_WRITES_PAUSED=1`,
keep artwork disabled, and use the pre-reviewed application rollback release.
Restore the recorded B2 audio settings only if that previous configuration was
working and the B2 audio smoke test passes. Resume writes only after Supabase
playback and the database postflight are clean. If the migration transaction
fails, it rolls back to 0038; rerun read-only preflight and inspect logs before
any retry. If 0039 committed and later checks fail, do not restore the old
database dump over live writes, downgrade, delete B2 objects, or revert quota
records; stop writes and use a reviewed forward repair. Keep the verified dump
as disaster recovery under the database recovery plan.

No production apply, deployment, secret change, artwork activation, commit, push,
or PR is authorized by this preparation.
