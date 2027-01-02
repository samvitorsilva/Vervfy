# B2 account-deletion worker provisioning

Status: preparation guide only. Do not provision credentials or enable either
worker until migrations 0057-0067, disposable PostgreSQL tests, and the provider
integration rehearsal have been separately reviewed. Both production gates stay
closed during migration and worker preparation.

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

## 0063-0067 upload-race, account guards, recovery, and hold audit

Run each Alembic revision separately through
`scripts/production_migration.py`; the runner authorizes only the named target
and requires its exact immediately preceding revision. Keep both physical
deletion gates closed throughout:

| Target | Required current revision |
| --- | --- |
| `0063_upload_finalization_deletion_lock` | `0062_b2_deletion_all_accounts` |
| `0064_protect_owner_a_account_deletion` | `0063_upload_finalization_deletion_lock` |
| `0065_protect_maintainer_storage_queue` | `0064_protect_owner_a_account_deletion` |
| `0066_terminal_cleanup_recovery` | `0065_protect_maintainer_storage_queue` |
| `0067_auditable_account_cleanup_holds` | `0066_terminal_cleanup_recovery` |

For each target, first run the runner's `check` with that exact
`--target-revision`, inspect the successful read-only preflight, and only then
separately authorize that target. Use the direct `vervfy_prod_migrator` login
and the project-ref confirmation required by the runner. Never use a
`head`/range upgrade or combine these targets into one authorization.
The command forms are:

```text
python -m scripts.production_migration check \
  --confirm-project-ref <confirmed-production-project-ref> \
  --target-revision <exact-target>
python -m scripts.production_migration upgrade \
  --confirm-project-ref <confirmed-production-project-ref> \
  --authorize-production-migration <exact-target> \
  --authorization-expires-at <UTC-expiry-within-15-minutes>
```

If a command reports an error after the revision has advanced, stop and
reconcile the exact database revision and postflight evidence before retrying.
Do not assume the transaction was rolled back or rerun the target blindly.

### Temporary schema-owner grants and DBA-only memberships

Do not give these privileges to an application or worker login. The direct
`vervfy_prod_migrator` login currently owns both `vervfy_storage` and
`vervfy_b2`; as schema owner, it may grant and revoke `CREATE` on those
schemas. This is schema-owner authority, not Supabase/Postgres administrator
access. Before issuing a grant, connect as the direct migrator and confirm the
identity and schema owners:

```sql
SELECT session_user,current_user,current_database();
SELECT n.nspname,pg_catalog.pg_get_userbyid(n.nspowner) AS owner
  FROM pg_catalog.pg_namespace n
 WHERE n.nspname IN ('vervfy_storage','vervfy_b2')
 ORDER BY n.nspname;
```

Continue only when both session and current user are
`vervfy_prod_migrator`, the database is `postgres`, and the two schema owners
are `vervfy_prod_migrator`. Before 0063, issue this grant as that schema
owner; retain it through 0067:

```sql
GRANT CREATE ON SCHEMA vervfy_storage
  TO vervfy_storage_lifecycle_owner;
```

Migrations 0063 and 0064 grant and revoke B2-schema `CREATE` inside their
transactions. In particular, 0063's revocation removes any earlier explicit
grant to the B2 owner. Before 0066 (after 0065), issue the following as the
`vervfy_b2` schema owner:

```sql
GRANT CREATE ON SCHEMA vervfy_b2 TO vervfy_b2_deletion_owner;
```

Keep this grant through 0067 as well. Migration 0067 updates the B2 enqueue
function and failure-code constraint; it does not open either physical
deletion gate.

The migrator cannot administer role memberships: it is not a superuser or
`CREATEROLE`, and its persistent owner memberships have no `ADMIN` option.
Only a DBA may add temporary SET-only memberships, and only if a current
owner inventory shows a required table/schema owner role for which
`vervfy_prod_migrator` lacks direct `SET` access. Identify the owners required
by 0066 and 0067 with:

```sql
SELECT 'table' AS object_type, n.nspname AS schema_name, c.relname AS object_name,
       pg_catalog.pg_get_userbyid(c.relowner) AS owner
  FROM pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE c.oid IN (
       'vervfy_storage.cleanup_jobs'::regclass,
       'vervfy_b2.account_deletion_items'::regclass
 )
UNION ALL
SELECT 'schema', n.nspname, NULL,
       pg_catalog.pg_get_userbyid(n.nspowner)
  FROM pg_catalog.pg_namespace n
 WHERE n.nspname IN ('vervfy_storage','vervfy_b2')
ORDER BY 1,2,3;
```

For each returned owner other than `vervfy_prod_migrator`, check direct SET
access before asking a DBA to grant anything:

```sql
SELECT pg_catalog.pg_has_role(
  'vervfy_prod_migrator','<quoted_owner_role>','SET'
);
```

Only if this is false, a DBA may add the membership, recording the exact role
name for later removal:

```sql
GRANT <quoted_owner_role> TO vervfy_prod_migrator
  WITH ADMIN FALSE, INHERIT FALSE, SET TRUE;
```

Never grant membership to the login itself or recreate the persistent
SET-only memberships for `vervfy_storage_lifecycle_owner` and
`vervfy_b2_deletion_owner`. In the production read-only snapshot at revision
0062, `cleanup_jobs` and both schemas were owned by the migrator;
`account_deletion_items` was owned by `vervfy_b2_deletion_owner`, covered by
the existing persistent SET-only membership. That snapshot required no
additional owner memberships; recheck current owners and access before 0066
and 0067.

After 0067 commits and its guarded postflight passes, the migrator revokes the
temporary schema grants as their owner:

```sql
REVOKE CREATE ON SCHEMA vervfy_storage
  FROM vervfy_storage_lifecycle_owner;
REVOKE CREATE ON SCHEMA vervfy_b2
  FROM vervfy_b2_deletion_owner;
```

For each temporary SET-only membership that a DBA actually added for 0066 or
0067,
have a DBA revoke only that recorded membership:

```sql
REVOKE <quoted_owner_role> FROM vervfy_prod_migrator;
```

Do not revoke the lifecycle owner's persistent table privileges or either
persistent SET membership. If a migration fails before 0067 commits, stop,
check the exact Alembic revision and transaction outcome, and do not revoke
prerequisites needed for a reviewed retry.

Verify the migration boundary and both closed gates after the series. The
migrator can read the revision directly; read each gate under its owner role:

```sql
SELECT version_num FROM public.alembic_version;
BEGIN;
SET LOCAL ROLE vervfy_storage_lifecycle_owner;
SELECT enabled FROM vervfy_storage.cleanup_gate WHERE singleton;
RESET ROLE;
SET LOCAL ROLE vervfy_b2_deletion_owner;
SELECT enabled FROM vervfy_b2.account_deletion_gate WHERE singleton;
RESET ROLE;
COMMIT;
```

Expect the exact revision `0067_auditable_account_cleanup_holds` and both gate
values `false`. After revocation, verify effective and explicit `CREATE`
privileges are absent:

```sql
SELECT
  pg_catalog.has_schema_privilege(
    'vervfy_storage_lifecycle_owner','vervfy_storage','CREATE'
  ) AS storage_create_remains,
  pg_catalog.has_schema_privilege(
    'vervfy_b2_deletion_owner','vervfy_b2','CREATE'
  ) AS b2_create_remains;
SELECT n.nspname,pg_catalog.pg_get_userbyid(a.grantor) AS grantor,
       pg_catalog.pg_get_userbyid(a.grantee) AS grantee,a.privilege_type
  FROM pg_catalog.pg_namespace n
 CROSS JOIN LATERAL pg_catalog.aclexplode(
       COALESCE(n.nspacl,pg_catalog.acldefault('n',n.nspowner))
  ) a
 WHERE n.nspname IN ('vervfy_storage','vervfy_b2')
   AND pg_catalog.pg_get_userbyid(a.grantee) IN (
       'vervfy_storage_lifecycle_owner','vervfy_b2_deletion_owner'
   )
   AND a.privilege_type='CREATE'
 ORDER BY n.nspname,a.grantee;
SELECT parent.rolname, member.rolname, m.admin_option,
       m.inherit_option, m.set_option
  FROM pg_catalog.pg_auth_members m
  JOIN pg_catalog.pg_roles parent ON parent.oid=m.roleid
  JOIN pg_catalog.pg_roles member ON member.oid=m.member
 WHERE member.rolname='vervfy_prod_migrator'
   AND parent.rolname IN (
       'vervfy_storage_lifecycle_owner','vervfy_b2_deletion_owner'
   )
 ORDER BY parent.rolname;
SELECT parent.rolname,member.rolname,m.admin_option,
       m.inherit_option,m.set_option
  FROM pg_catalog.pg_auth_members m
  JOIN pg_catalog.pg_roles parent ON parent.oid=m.roleid
  JOIN pg_catalog.pg_roles member ON member.oid=m.member
 WHERE member.rolname='vervfy_prod_migrator'
   AND parent.rolname IN ('<recorded_temporary_owner_role>');
```

Both effective CREATE results must be false and the explicit ACL query must
return no rows. The persistent membership query must still return exactly the
two owner rows, each SET-only (`admin_option=false`, `inherit_option=false`,
`set_option=true`). The recorded temporary-membership query must return no
rows. Confirm worker-function ACLs with the runner's postflight; do not infer
production permissions from a local test.

### 0067 hold-reason semantics

Migration 0067 persists only fixed reason codes. Both Supabase enqueue paths use
`legacy_object`, `object_reserved`, `object_uploading`, or `object_on_hold`;
B2 enqueue holds use `source_object_not_ready`. Existing held rows without a
recorded cause are marked `unrecorded_hold_reason`, which intentionally does
not guess at their historical cause. This metadata-only backfill changes no
queue status and does not contact or delete provider objects. The migration
also excludes both protected owners from Supabase claims and preserves the
validated B2 failure code when retry exhaustion moves an item to manual
review. Never include provider responses, URLs, object keys, credentials, or
exception text in these reason fields.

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


Both physical-deletion workers are managed by `AccountDeletionRuntime` in the
existing `vervfy-api` process. They are independent workers with separate
provider credentials and independent enable flags; neither requires a separate
Render Cron Job or Background Worker service. Keep both workers disabled until
their gates, credentials, and activation have been separately reviewed.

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

## Worker deployment in the Vervfy API service

Both provider workers are constructed and supervised by
`account_deletion_runtime.AccountDeletionRuntime`, which starts from the
FastAPI lifespan in `server.py`. Render runs one `vervfy-api` web service; the
workers run as managed background threads in that service process, not as
separate Render service types. Their startup flags are independent:

- **Supabase Storage:** configure the storage worker's dedicated
  `storage_cleanup_worker` database login, verified CA, project API key, and
  dedicated Auth identity as dashboard-managed secrets on `vervfy-api`:
  `VERVFY_STORAGE_CLEANUP_DATABASE_URL`,
  `VERVFY_STORAGE_CLEANUP_POOLER_HOST`,
  `VERVFY_STORAGE_CLEANUP_CA_FILE`,
  `VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY`,
  `VERVFY_STORAGE_CLEANUP_AUTH_USER_ID`,
  `VERVFY_STORAGE_CLEANUP_AUTH_EMAIL`, and
  `VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD`. The worker starts only when
  `VERVFY_PHYSICAL_STORAGE_CLEANUP=1`; keep it `0` until separately approved.
  The database namespace gate is also required before it claims work.
- **B2:** configure the dedicated `b2_deletion_worker` database login and
  narrowly scoped B2 deletion key as dashboard-managed secrets on `vervfy-api`.
  The worker starts only when `VERVFY_B2_DELETION_WORKER_ENABLED=1`; keep it
  `0` during preparation. Do not reuse the upload/playback key.

The repository's `render.yaml` keeps these credentials and flags dashboard
managed (`sync: false`). The presence of a configured key does not mean the
worker is enabled: verify the actual enable flag and startup logs in Render.
Do not create a separate worker service unless the deployment architecture is
deliberately changed and separately reviewed.

## B2 worker settings

Only after the role, B2 key, migrations, and disposable rehearsal have passed,
the existing `vervfy-api` service may be configured with these values:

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

The B2 worker refuses startup unless the environment is production and the
connected database identity is exactly `b2_deletion_worker`; it refuses to
claim work while the database gate is closed. The dedicated key is checked
against the configured bucket, `media/` prefix, and `listFiles`/`deleteFiles`
capabilities. Session-pooler mode is restricted to the explicitly configured
`VERVFY_B2_DELETION_POOLER_HOST`, port 5432, and project-scoped worker username.
Do not set the enable flag to 1 as part of setup.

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
