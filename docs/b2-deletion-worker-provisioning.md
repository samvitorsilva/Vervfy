# B2 account-deletion worker provisioning

Status: provisioning reference only. Production is at Alembic revision
`0067_auditable_account_cleanup_holds`. The Supabase Storage and B2 database
gates are both closed. The corresponding Render worker flags must remain
`VERVFY_PHYSICAL_STORAGE_CLEANUP=0` and
`VERVFY_B2_DELETION_WORKER_ENABLED=0`. Provisioning or testing does not
authorize activation, deployment, or customer-object deletion.

## Runtime arrangement

Both provider workers run independently inside the existing `vervfy-api`
process, managed by `AccountDeletionRuntime`. They are not separate Render
Background Worker services and do not require a Cron Job. Each worker has its
own process enable flag, dedicated database login, provider credentials, and
database gate. All controls must remain closed until separately authorized.

The current Render service is the existing `vervfy-api` web service. Do not
create a second worker service or cron schedule for either provider.

## Current production prerequisites

The production database has the dedicated roles and schemas:

- `storage_cleanup_worker` (LOGIN, restricted)
- `b2_deletion_worker` (LOGIN, restricted)
- `vervfy_b2_deletion_owner` (NOLOGIN, restricted)
- `vervfy_storage` and `vervfy_b2`

The claim routines are SECURITY DEFINER and owned by their dedicated lifecycle
owners. Worker EXECUTE permissions are scoped to the relevant claim routines;
application runtime roles do not receive claim permission. The gate-setting
routines are restricted to the production migration login.

A read-only production audit confirmed both gate rows were `enabled=false`.
Render's environment-variable listing confirmed the expected configuration key
names exist, but that listing does not reveal or prove secret values. Startup
logs separately reported both worker flags effectively disabled and successful
provider preflight checks at the time of those logs. Re-check current runtime
state before any future authorized operation; do not infer current secret values
or flag values from key presence.

Production Alembic migration 0067 adds the latest cleanup hold and claim-side
protections. The earlier 0057/0058 migration installation sequence below is
historical and must not be used as a current production migration procedure.
Do not replay or reapply those migrations.

## B2 database identity

The dedicated B2 roles are:

- `vervfy_b2_deletion_owner`: NOLOGIN, NOINHERIT, NOSUPERUSER,
  NOCREATEDB, NOCREATEROLE, NOREPLICATION, NOBYPASSRLS.
- `b2_deletion_worker`: LOGIN, NOINHERIT, NOSUPERUSER, NOCREATEDB,
  NOCREATEROLE, NOREPLICATION, NOBYPASSRLS.
- `vervfy_prod_migrator`: existing restricted migration login with SET-only,
  non-admin access to the owner role.

Do not grant either B2 role to `postgres`, `app_runtime`, or another
application role. The worker must connect as exactly `b2_deletion_worker`.
For IPv4-only hosts, use the Supabase shared **session** pooler (port 5432),
with username `b2_deletion_worker.<PROJECT-REF>`, the exact hostname copied
from the Supabase Connect dialog, the production CA, and
`sslmode=verify-full`. Do not use transaction-pooler mode.

## Backblaze B2 application key

Use a dedicated application key; never reuse upload/playback credentials or an
account-wide master key.

Required scope:

- Restrict to the Vervfy audio bucket.
- Restrict the key prefix to `media/` where supported.
- Grant only `listFiles` and `deleteFiles`.
- Do not grant upload, download/read, bucket creation/deletion, bucket listing,
  or account-administration capabilities.

The S3-compatible boundary independently checks the configured endpoint,
exact bucket, canonical `media/<object-uuid>` key, version-list pagination,
and exact version ID. It rejects operations other than version listing and
exact-version deletion. Code checks do not replace provider-side key scoping.

A real-provider rehearsal must use a separately provisioned disposable bucket
or equivalent isolated provider test account, with dedicated test credentials.
It must verify exact-version listing/deletion and confirm that unrelated
synthetic objects remain. Do not test using customer objects, orphaned objects,
historical held queue items, or the production audio bucket. The current B2
unit tests use a fake provider; they are not real-provider integration evidence.

## Render configuration reference

The existing `vervfy-api` service may contain these settings, but do not change
them as part of this documentation or rehearsal preparation:

- `VERVFY_B2_DELETION_DATABASE_URL`: dedicated worker URL using
  `b2_deletion_worker` and `sslmode=verify-full`.
- `VERVFY_B2_DELETION_POOLER_HOST`: exact approved session-pooler hostname.
- `VERVFY_B2_DELETION_CA_FILE`: absolute path to trusted CA bundle.
- `VERVFY_B2_DELETION_KEY_ID` and
  `VERVFY_B2_DELETION_APPLICATION_KEY`: dedicated restricted key.
- `VERVFY_B2_DELETION_WORKER_ENABLED=0`.
- `VERVFY_B2_DELETION_BATCH_SIZE=1`.
- `VERVFY_B2_DELETION_LEASE_SECONDS=600` (accepted range 600–900).
- `VERVFY_B2_DELETION_POLL_SECONDS=30`.

The worker claims one object per lease. Stale or ambiguous provider operations
must not be treated as verified deletion; completion requires exact lease-token
and expiry checks plus provider absence verification.

## Supabase Storage worker reference

The Supabase worker also runs inside `vervfy-api`. It uses a dedicated
`storage_cleanup_worker` database login, dedicated Auth identity, dedicated
project API key, CA, and session-pooler connection. Its process flag remains
`VERVFY_PHYSICAL_STORAGE_CLEANUP=0`. The Supabase database gate remains closed.

A Supabase provider rehearsal must use an isolated test project or disposable
bucket/namespace with dedicated test credentials and synthetic test-owned data.
The existing isolated storage tests use a synthetic in-memory adapter and
disposable PostgreSQL; they do not prove real Supabase provider deletion.

## Rehearsal and activation boundary

Before any future activation, separately review a real-provider synthetic
rehearsal for each provider. Evidence must cover database outbox/claim behavior,
provider-side exact-object deletion, independent absence confirmation, retry
and ambiguous-timeout handling, and preservation of unrelated synthetic
objects. Verify provider key restrictions independently.

Both database gates and both Render flags must remain closed throughout
provisioning and isolated rehearsal. Enabling a process flag alone does not
authorize work; opening a database gate alone does not authorize work. A
separate explicit authorization and release review are required before changing
either control. Never use the maintainer account, customer data, or unattributed
orphaned objects as test material.
