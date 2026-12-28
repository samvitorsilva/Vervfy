# B2 account-deletion worker provisioning

Status: preparation guide only. Do not provision credentials or enable the worker
until migrations 0057/0058, disposable PostgreSQL tests, and the provider
integration rehearsal have been separately reviewed. Both production gates stay
closed during provisioning.

## Required production migration order

The Alembic and Supabase Storage changes are deliberately staged. Keep both
physical-deletion gates closed throughout:

1. From the exact Alembic 0056 source, run the production migration runner's
   read-only check.
2. Run `scripts/preflight_0057_storage_lifecycle.sql` as the DBA, then
   authorize only `0057_b2_account_deletion_outbox` with the direct
   `vervfy_prod_migrator` login.
3. After the 0057 production postflight succeeds, run
   `scripts/postflight_0057_storage_lifecycle.sql` as the DBA.
4. Apply the tracked Supabase migration using the Supabase CLI migration
   workflow (`supabase db push`) as `postgres`, after checking the pending
   migration list so only reviewed migrations will run. This records the
   version in `supabase_migrations.schema_migrations`, which the Alembic
   runner verifies. The migration creates Storage policies through Supabase's
   supported policy-grant mechanism without assuming or changing
   `supabase_storage_admin`. Its preflight requires the 0057 B2 gate to exist
   and verifies it remains closed.
5. Run `scripts/preflight_0058_storage_cleanup.sql` as `postgres`.
   This temporarily grants the lifecycle owner CREATE on `public` and
   `vervfy_storage`, and verifies the persistent 0046 SET ROLE membership.
   The migration login cannot grant the schema privileges itself.
6. From the exact Alembic 0057 source, run the production migration runner's
   read-only check and then authorize
   `0058_storage_cleanup_api_permissions`. It verifies the Supabase
   migration and temporary DBA grants before creating the Auth allowlist and
   token hook.
7. After the 0058 production postflight succeeds, run
   `scripts/postflight_0058_storage_cleanup.sql` as `postgres` to
   revoke both temporary CREATE grants while preserving the persistent 0046
   SET ROLE membership.

If 0058 fails and Alembic remains at exact revision 0057, inspect the failure
and use `scripts/rollback_preflight_0058_storage_cleanup.sql` to remove only
the temporary grants before retrying. Never use that rollback after 0058
commits.

Do not target 0058 directly from 0056 or combine the Supabase SQL migration
with an Alembic upgrade. Migration authorization does not authorize worker
activation or object deletion.

## 0057 storage-lifecycle DBA prerequisites

In production, the direct `vervfy_prod_migrator` login owns
`vervfy_storage` and `vervfy_storage.objects`. Preserve that existing
ownership; do not transfer either object or add the login to a broader role
to make the migration pass.

After the read-only 0056 preflight and before authorizing 0057, a database
administrator must run
`scripts/preflight_0057_storage_lifecycle.sql` in the production SQL editor.
It requires the exact 0056 revision, verifies the existing schema/table and
restricted lifecycle role, grants only the two temporary lifecycle-owner
privileges, and verifies the persistent 0046 lifecycle-owner membership:

- temporary `CREATE` on `vervfy_storage` to
  `vervfy_storage_lifecycle_owner`, needed to create its SECURITY DEFINER
  routines;
- `DELETE` on `vervfy_storage.recording_claims` to that same owner role,
  needed for tenant-bound claim cleanup;
- `vervfy_prod_migrator` already owns `vervfy_storage` and
  `vervfy_storage.objects` in production, so its schema `USAGE` and table
  `TRIGGER` capabilities are ownership-derived. The scripts verify these
  capabilities but do not grant or revoke them;
- the persistent 0046 membership granting `vervfy_prod_migrator` SET-only,
  non-admin, non-inherited access to `vervfy_storage_lifecycle_owner`.
  The preflight verifies this existing membership; it must not be recreated
  or revoked by the 0057 scripts.

Then run the Alembic 0057 migration using the direct migration login. The
migration fails closed if either temporary lifecycle-owner privilege,
its ownership-derived migrator capabilities, or the persistent 0046 SET
membership is missing.
Immediately after the migration commits, run
`scripts/postflight_0057_storage_lifecycle.sql` as the database administrator.
It requires exact revision 0057, verifies the new routines are owned by the
lifecycle owner and the B2 gate remains closed, revokes only the temporary
lifecycle schema `CREATE` grant, and verifies the lifecycle owner's narrow
table `DELETE` privilege and persistent 0046 SET membership remain. Existing
migration-login ownership is untouched.

Both SQL scripts are transactional and abort on a revision or privilege
mismatch. If 0057 fails and Alembic remains at exact revision 0056, inspect the
failure and use `scripts/rollback_preflight_0057_storage_lifecycle.sql` to
remove only the temporary grants before retrying. Never use that rollback
after 0057 commits. Do not run these scripts on another database.


The worker runs inside the existing `vervfy-api` process. It does not need a
separate Render service. Its database login and B2 application key must be
separate from all upload, playback, and application credentials.

## Database roles

Migration 0057 verifies these pre-existing roles; it does not create them:

- `vervfy_b2_deletion_owner`: NOLOGIN, NOINHERIT, NOSUPERUSER,
  NOCREATEDB, NOCREATEROLE, NOREPLICATION, NOBYPASSRLS.
- `b2_deletion_worker`: LOGIN, NOINHERIT, NOSUPERUSER, NOCREATEDB,
  NOCREATEROLE, NOREPLICATION, NOBYPASSRLS.
- `vervfy_prod_migrator`: the existing direct migration login. It must be
  able to SET ROLE to the owner, with no admin option and no inherited
  privileges from that membership.

Have the database administrator provision the two B2-specific roles
through the approved privileged database channel before attempting migration
0057. Do not grant either B2 role to `postgres`, `app_runtime`, or any
application role. For the B2-specific roles, the only expected non-platform
membership is `vervfy_b2_deletion_owner` granted to
`vervfy_prod_migrator` with INHERIT FALSE and SET TRUE. Separately, preserve
the persistent 0046 membership that grants `vervfy_prod_migrator` SET-only
access to `vervfy_storage_lifecycle_owner`; the 0057/0058 DBA scripts verify
but never create or revoke that membership.

The migration requires USAGE on schema `public` for the owner role. It
temporarily grants CREATE on `vervfy_b2` while creating the owner-controlled
outbox objects, then removes CREATE before commit. It grants the worker USAGE
on `vervfy_b2` and EXECUTE only on the six queue procedures. It does not
grant the worker table DML or access to `public.users`, tracks, upload jobs,
or immutable B2 object/mapping ledgers.

Set the worker login password through the approved secret/password channel
(for example, an interactive password prompt), never in a checked-in SQL file,
shell history, issue, or chat. The direct Supabase database hostname may be used
where IPv6 connectivity is available. For IPv4-only hosts such as Render, use
the Supabase shared **session** pooler (port 5432), not transaction mode. The
session-pooler username must be `b2_deletion_worker.<PROJECT-REF>`. Copy the
exact pooler hostname from the Supabase Connect dialog; do not infer its cluster
index from the project region. The connection must use the production CA with
`sslmode=verify-full`.

## Backblaze B2 application key

Create a new application key dedicated to deletion. Do not reuse the existing
upload/playback key or an account-wide master key.

Required scope:

- Restrict it to the Vervfy audio bucket.
- Restrict its key prefix to `media/` if the B2 console supports that
  restriction for the bucket key.
- Grant only the provider capabilities needed for version enumeration and
  exact-version deletion: `listFiles` and `deleteFiles`.
- Do not grant file upload, file read/download, bucket creation/deletion,
  bucket listing, or account administration capabilities.

The S3-compatible boundary in `b2_deletion_s3.py` independently checks the
configured endpoint, exact bucket, canonical `media/<object-uuid>` key,
version-list pagination, and exact version ID. It rejects all operations
except `ListObjectVersions` and exact-version `DeleteObject`. These code
checks are defense in depth, not a substitute for the narrower B2 key scope.

Before activation, verify the effective key restrictions in the B2 console
and test with a synthetic disposable object. Confirm that listing and deleting
an exact version work, while upload, download, another bucket, and a key
outside `media/` are denied. Do not test against customer or orphaned objects.

## Existing Render service settings

Only after the role, B2 key, migrations, and disposable rehearsal have passed,
the existing `vervfy-api` service may be configured with these secret values:

- `VERVFY_B2_DELETION_DATABASE_URL`: direct production URL using
  `b2_deletion_worker`, or shared session-pooler URL using
  `b2_deletion_worker.<PROJECT-REF>`, with `sslmode=verify-full` and the CA path.
- `VERVFY_B2_DELETION_POOLER_HOST`: exact hostname copied from the Supabase
  Connect dialog when using the shared session pooler. The worker requires
  this explicit host allowlist and rejects other pooler hosts.
- `VERVFY_B2_DELETION_CA_FILE`: absolute path to the trusted CA bundle
  available in the service runtime.
- `VERVFY_B2_DELETION_KEY_ID`
- `VERVFY_B2_DELETION_APPLICATION_KEY`
- `VERVFY_B2_DELETION_WORKER_ENABLED=0` until separately authorized.
- `VERVFY_B2_DELETION_BATCH_SIZE=1` (the code now rejects larger values).
- `VERVFY_B2_DELETION_LEASE_SECONDS=600` (accepted range 600–900).
- `VERVFY_B2_DELETION_POLL_SECONDS=30`

The worker refuses startup unless the environment is production, the connected
database identity is exactly `b2_deletion_worker`, the database gate is
installed and enabled, and the B2 credentials are distinct from upload and
playback credentials. Session-pooler mode is restricted to the explicitly
configured `VERVFY_B2_DELETION_POOLER_HOST`, port 5432, and the project-scoped
worker username. The API runtime starts no worker unless its explicit
flag is set. Do not set that flag to 1 as part of setup.

## Lease and concurrency policy

The worker claims exactly one object per database lease. It does not hold a
batch of future jobs while processing a slow provider request. The configured
lease has a 600-second minimum, while the S3 client uses one attempt per
request and bounded connect/read timeouts. A stale lease cannot transition to
verified completion because every state transition checks its lease token and
expiry. Any expired or ambiguous operation is reconciled by a later claim;
it is never treated as proof of deletion.

This is a conservative operating limit, not a substitute for a real provider
integration test under worst-case pagination. Keep the worker disabled if the
measured end-to-end request duration can approach the lease deadline.

## Activation remains separate

Provisioning credentials does not authorize cleanup. Migration 0057's
`vervfy_b2.account_deletion_gate` and migration 0056's Supabase
`vervfy_storage.cleanup_gate` must remain closed until the complete
disposable-account test verifies the database outbox, provider-side deletion,
independent absence, retry behavior, and preservation of unrelated synthetic
objects. Never use the Nate account, customer data, or unattributed orphaned
objects as test material.
