# Production execution runbook: account RLS migration 0046

**Status:** prepared for separately approved execution; migration not executed.
This document is not authorization to run the migration.

## Previously verified read-only catalog state

The last direct production catalog inspection used the approved read-only
connection and reported the following selected facts. It was not the
production runner's `check` command and should not be represented as a complete
runner preflight:

| Check | Observed result |
|---|---|
| Project reference and host | `llxmskxxchpmeavorusj`; `db.llxmskxxchpmeavorusj.supabase.co` |
| Database and schema | `postgres`; current schema `public` |
| Server | PostgreSQL 17.11 |
| Connected identity | `session_user=current_user=vervfy_prod_migrator` |
| Migration role | LOGIN, non-superuser, no BYPASSRLS, CREATEDB, CREATEROLE, or REPLICATION; NOINHERIT |
| Current Alembic revision | Exactly `0045_recording_upload_recovery` |
| Private schema | `vervfy_rls` absent |
| Required migration privileges | Database CREATE and `public` USAGE/CREATE present |
| Target relations | The five 0046 tables exist and are owned by `vervfy_prod_migrator`; RLS is not yet enabled, as expected before migration |
| Provider read role memberships | `supabase_etl_admin` and `supabase_read_only_user` are each granted `pg_read_all_data` by `supabase_admin` with `ADMIN=false, INHERIT=true, SET=true` |
| Application-facing role paths | No `app_runtime`, `anon`, `authenticated`, `service_role`, or checked capability role inherits or can SET to `pg_read_all_data` or either provider role |

This evidence is time-bound. The runner's `check` verifies connection
identity/TLS, migration role and ownership, expected source revision,
prerequisite role graph, and absence of `vervfy_rls`. It does **not** call
0046's provider-membership check. Immediately before execution, run that
runner check and the provider-specific read-only queries below; stop if any
result differs from the expected state. Migration 0046 repeats its provider
membership and application-reachability checks before the first mutation.
The repository has one Alembic head: `0046_account_rls_remediation`.

The production read-only query earlier returned RLS disabled for all target
tables. That is the expected **pre-migration** state and is not a successful
postflight. Do not treat this preflight as evidence that migration 0046 has
been applied.

## Required approvals and safeguards

Before scheduling execution, record approval from:

- The database owner/authorized DBA for the exact project, migration revision,
  maintenance window, and migration operator.
- The application/service owner for the planned release compatibility and
  postflight gate.
- Supabase Support/provider liaison confirming that the existing
  `supabase_etl_admin` and `supabase_read_only_user` memberships remain
  unchanged and that the migration's provider-role policy is acceptable.

Use the direct production endpoint and the restricted
`vervfy_prod_migrator` login, with TLS certificate verification. Keep the
credential in the approved secret store; never put the password in shell
history, process arguments, logs, this document, or a ticket. Confirm that an
isolated, restorable backup/PITR recovery point is available and that the
operator knows the approved restore procedure before starting.

Stop/coordinate application writes only if the approved operational plan
requires it; this migration changes RLS and ACLs for account tables and must
not be applied while incompatible application code is serving requests.
Verify the compatible release and emergency maintenance/read-only mode are
available. Do not independently change provider grants, role options, or
application configuration as part of this runbook.

## Runner environment and command

For this production execution, use the direct endpoint: upgrades reject
Session Pooler mode (the runner permits it only for `check`). The runner
requires the project reference, expected database/user, password-bearing
production URL, and readable CA bundle. Set the URL through the approved
secret mechanism; do not print it. It must
resolve to `postgresql+psycopg`, host
`db.llxmskxxchpmeavorusj.supabase.co`, port `5432`, database `postgres`, user
`vervfy_prod_migrator`, and query options `sslmode=verify-full` plus
`sslrootcert` matching `VERVFY_PRODUCTION_CA_FILE`.

Set the following non-secret values in the approved runner environment:

```sh
export VERVFY_ENVIRONMENT=production
export VERVFY_PRODUCTION_PROJECT_REF=llxmskxxchpmeavorusj
export VERVFY_PRODUCTION_EXPECTED_DATABASE=postgres
export VERVFY_PRODUCTION_EXPECTED_USER=vervfy_prod_migrator
export VERVFY_PRODUCTION_CONNECTION_MODE=direct
export VERVFY_PRODUCTION_CA_FILE=/secure/path/to/approved-supabase-ca.pem
```

Inject `VERVFY_PRODUCTION_DATABASE_URL` through the approved secret-manager
mechanism without echoing or placing its value in shell history or arguments.
The runner rejects
`DATABASE_URL`, `MIGRATION_DATABASE_URL`, session-pooler mode, and libpq
`PG*` connection overrides.

First perform the final read-only runner check:

```sh
python scripts/production_migration.py check \
  --confirm-project-ref llxmskxxchpmeavorusj
```

Require exit status 0 and the message that the read-only preflight passed at
`0045_recording_upload_recovery`. Reconfirm all approvals and the maintenance
window. The runner does not check the two provider membership edges or the
application-role paths to them, so run this supplemental read-only SQL as part
of the same pre-execution gate:

```sql
BEGIN TRANSACTION READ ONLY;

-- Expect exactly three rows: the two exact migration-checked provider edges
-- and the observed postgres edge. Require the exact grantor/options shown in
-- the invariant table below.
SELECT granted.rolname AS granted_role, member.rolname AS member_role,
       grantor.rolname AS grantor_role,
       m.admin_option,m.inherit_option,m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS granted ON granted.oid=m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid=m.member
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=m.grantor
WHERE granted.rolname='pg_read_all_data'
  AND member.rolname IN (
      'supabase_etl_admin','supabase_read_only_user','postgres'
  )
ORDER BY member.rolname;

-- Expect no rows: application-facing roles cannot inherit or SET to
-- pg_read_all_data or either provider role.
SELECT app.rolname AS application_role,
       holder.rolname AS provider_role,
       pg_catalog.pg_has_role(app.oid,holder.oid,'USAGE') AS inherit_path,
       pg_catalog.pg_has_role(app.oid,holder.oid,'SET') AS set_path
FROM pg_catalog.pg_roles AS app
CROSS JOIN pg_catalog.pg_roles AS holder
WHERE app.rolname IN (
    'app_runtime','anon','authenticated','service_role',
    'google_auth_lookup','vervfy_identity_lookup_owner',
    'vervfy_identity_lookup','vervfy_rls_data_owner',
    'vervfy_storage_lifecycle_owner','vervfy_storage_cleanup',
    'storage_cleanup_worker'
)
  AND holder.rolname IN (
      'pg_read_all_data','supabase_etl_admin','supabase_read_only_user'
  )
  AND (
      pg_catalog.pg_has_role(app.oid,holder.oid,'USAGE')
      OR pg_catalog.pg_has_role(app.oid,holder.oid,'SET')
  )
ORDER BY app.rolname,holder.rolname;

ROLLBACK;
```

Only after both gates pass, obtain an explicit, time-limited authorization
from the approver.
Set `MIGRATION_AUTHORIZATION_EXPIRY` to a real UTC RFC3339 timestamp ending in
`Z`, in the future and no more than 15 minutes ahead. Immediately run **once**:

```sh
python scripts/production_migration.py upgrade \
  --confirm-project-ref llxmskxxchpmeavorusj \
  --authorize-production-migration 0046_account_rls_remediation \
  --authorization-expires-at "$MIGRATION_AUTHORIZATION_EXPIRY"
```

Do not run raw `alembic upgrade`, `upgrade head`, a range upgrade, or a second
upgrade attempt. The runner checks the direct migration identity, TLS,
project/database/user, revision, migration chain, role graph, exact 0046
authorization, and expiry (maximum 15 minutes), holds the migration advisory
lock, and runs its migration transaction/postcondition checks. Treat any
nonzero exit, timeout, lost connection, ambiguous result, or missing success
message as an incident; do not automatically retry.

## Post-migration verification

Run the linked full postflight section and the summary SQL below in separate
approved read-only transactions; do not concatenate their `BEGIN`/`ROLLBACK`
wrappers. Connect through the approved read-only audit service as
`vervfy_prod_migrator` (or approved catalog-audit identity). Run the checks in
read-only mode and retain sanitized output. Do not include credentials or
application row contents. The expanded expected policy
definitions, ACL checks, and function inspection are in
[`account-rls-0046-production-verification.md`](account-rls-0046-production-verification.md),
section **Postflight**; execute that full section as well as these summary
checks.

```sql
BEGIN TRANSACTION READ ONLY;

-- Identity and exact revision.
SELECT current_database() AS database_name,
       session_user, current_user, current_schema(),
       current_setting('server_version') AS server_version;
SELECT version_num FROM public.alembic_version;

-- Expect exactly the five target tables, owned by the migration login,
-- with both RLS flags true.
SELECT c.relname,
       pg_catalog.pg_get_userbyid(c.relowner) AS owner,
       c.relrowsecurity, c.relforcerowsecurity
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
WHERE n.nspname='public'
  AND c.relname IN (
      'users','artist_images','track_cover_cache','auth_sessions',
      'alembic_version'
  )
ORDER BY c.relname;

-- Expect 14 exact policies. Inspect every command, role, USING and CHECK
-- expression against _verify_after() in migration 0046 and the linked
-- verification document.
SELECT c.relname AS table_name, p.polname, p.polcmd, p.polpermissive,
       ARRAY(
           SELECT r.rolname
           FROM unnest(p.polroles) AS x(role_oid)
           JOIN pg_catalog.pg_roles AS r ON r.oid=x.role_oid
           ORDER BY r.rolname
       ) AS roles,
       pg_catalog.pg_get_expr(p.polqual,p.polrelid) AS using_expression,
       pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid) AS check_expression
FROM pg_catalog.pg_policy AS p
JOIN pg_catalog.pg_class AS c ON c.oid=p.polrelid
WHERE p.polrelid IN (
    'public.users'::regclass,
    'public.artist_images'::regclass,
    'public.track_cover_cache'::regclass,
    'public.auth_sessions'::regclass,
    'public.alembic_version'::regclass
)
ORDER BY c.relname,p.polname;

-- The schema owner must be the migration login. Only app_runtime and the
-- data owner may have non-owner USAGE ACLs; no PUBLIC ACL is allowed.
SELECT n.nspname, pg_catalog.pg_get_userbyid(n.nspowner) AS schema_owner,
       grantee.rolname AS grantee,
       grantor.rolname AS grantor,
       acl.privilege_type, acl.is_grantable
FROM pg_catalog.pg_namespace AS n
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(n.nspacl,pg_catalog.acldefault('n'::"char",n.nspowner))
) AS acl
LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
WHERE n.nspname='vervfy_rls'
ORDER BY grantee.rolname,acl.privilege_type;

-- Expect no rows: the migration creates only the private-schema routines,
-- not tables, views, sequences, or other relations. This is especially
-- important because pg_read_all_data gives the provider roles read access to
-- tables and USAGE on every schema.
SELECT c.relname,c.relkind,
       pg_catalog.pg_get_userbyid(c.relowner) AS owner
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
WHERE n.nspname='vervfy_rls'
ORDER BY c.relname;

-- Every provider membership must remain unchanged, including grantor/options.
SELECT granted.rolname AS granted_role, member.rolname AS member_role,
       grantor.rolname AS grantor_role,
       m.admin_option,m.inherit_option,m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS granted ON granted.oid=m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid=m.member
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=m.grantor
WHERE granted.rolname='pg_read_all_data'
  AND member.rolname IN (
      'supabase_etl_admin','supabase_read_only_user','postgres'
  )
ORDER BY member.rolname;

-- These application-facing roles must not inherit or SET into either
-- provider role or pg_read_all_data. Expect no rows.
SELECT app.rolname AS application_role,
       holder.rolname AS provider_role,
       pg_catalog.pg_has_role(app.oid,holder.oid,'USAGE') AS inherit_path,
       pg_catalog.pg_has_role(app.oid,holder.oid,'SET') AS set_path
FROM pg_catalog.pg_roles AS app
CROSS JOIN pg_catalog.pg_roles AS holder
WHERE app.rolname IN (
    'app_runtime','anon','authenticated','service_role',
    'google_auth_lookup','vervfy_identity_lookup_owner',
    'vervfy_identity_lookup','vervfy_rls_data_owner',
    'vervfy_storage_lifecycle_owner','vervfy_storage_cleanup',
    'storage_cleanup_worker'
)
  AND holder.rolname IN (
      'pg_read_all_data','supabase_etl_admin','supabase_read_only_user'
  )
  AND (
      pg_catalog.pg_has_role(app.oid,holder.oid,'USAGE')
      OR pg_catalog.pg_has_role(app.oid,holder.oid,'SET')
  )
ORDER BY app.rolname,holder.rolname;

-- The provider roles inherit schema USAGE via pg_read_all_data, but must not
-- have CREATE or EXECUTE on the migration's protected routines.
SELECT r.rolname,
       pg_catalog.has_schema_privilege(r.oid,'vervfy_rls','USAGE') AS can_use,
       pg_catalog.has_schema_privilege(r.oid,'vervfy_rls','CREATE') AS can_create,
       p.oid::pg_catalog.regprocedure::text AS function_signature,
       pg_catalog.has_function_privilege(r.oid,p.oid,'EXECUTE') AS can_execute
FROM pg_catalog.pg_roles AS r
CROSS JOIN pg_catalog.pg_proc AS p
WHERE r.rolname IN ('supabase_etl_admin','supabase_read_only_user')
  AND p.pronamespace=pg_catalog.to_regnamespace('vervfy_rls')
ORDER BY r.rolname,function_signature;

ROLLBACK;
```

Expected results:

- One revision row: `0046_account_rls_remediation`.
- Five target table rows, each owned by `vervfy_prod_migrator` with
  `relrowsecurity=true` and `relforcerowsecurity=true`.
- Exactly 14 policy rows with definitions matching the migration and linked
  verification SQL.
- Private schema owned by `vervfy_prod_migrator`; no PUBLIC entry; non-owner
  ACLs exactly `app_runtime USAGE` and `vervfy_rls_data_owner USAGE`, each
  granted by the migration login without grant option.
- Provider membership rows retain `supabase_admin` grantor and exactly
  `ADMIN=false, INHERIT=true, SET=true` for both named provider roles.
  `postgres`'s existing membership remains
  `supabase_admin / ADMIN=true, INHERIT=true, SET=true`.
- No application-facing membership path in the final query.
- No relations exist in `vervfy_rls`; the provider roles do have effective
  schema USAGE from `pg_read_all_data`, but must have no CREATE or EXECUTE
  on the seven protected functions. Do not represent these provider roles as
  having zero effective schema access.
- The linked postflight SQL must confirm exact direct table ACLs and runtime
  privileges, no exposed-role table access, expected private schema access,
  exactly seven SECURITY DEFINER functions with pinned
  `search_path=pg_catalog,pg_temp`, owner `vervfy_rls_data_owner`, and exactly
  owner plus `app_runtime` EXECUTE ACL entries. Compare stored function bodies
  and result metadata with migration 0046.

Any missing, extra, or mismatched row is a **FAIL**. Stop rollout, preserve
the evidence, and do not patch ACLs, rerun the migration, or bypass a check.

## Backup, failure, and recovery

0046 is forward-only; its downgrade raises intentionally. Do not plan on
`alembic downgrade` as rollback. PostgreSQL transactional DDL means ordinary
exceptions during the migration transaction should roll back that transaction,
but a lost connection or runner acknowledgement can leave the outcome
ambiguous. Always reconnect read-only and inspect `alembic_version`, table RLS,
policies, schema, functions, and exact grants before deciding the next action.

If the run fails before commit and the database is confirmed still at 0045
with no private schema or partial postconditions, retain logs and stop for DBA
review. Do not rerun without diagnosing the exact failure and repeating the
approved preflight.

If the database reports 0046 but the runner returned an error, or if any
postflight check fails:

1. Stop application rollout and do not retry the migration.
2. Keep the provider memberships and their options unchanged. Do not issue
   compensating grants/revokes or drop the private schema/functions.
3. Use a separate read-only session to collect the complete postflight,
   revision, identity, and sanitized runner output. Escalate to the DBA and
   Supabase Support.
4. Keep the application in the approved maintenance/read-only mode or use the
   pre-reviewed compatible release. Because the revision may have committed,
   do not assume the migration transaction rolled back.
5. Recover with a separately reviewed **forward fix** only after exact
   evidence and approvals. If disaster recovery requires restoring a backup,
   restore to an isolated target first, validate application data and provider
   state, and follow the approved Supabase PITR/cutover procedure. Never
   overwrite the live database from a pre-migration backup without a distinct
   recovery approval and reconciliation plan.

## Provider membership invariant

The following production-managed edges are a hard invariant before, during,
and after execution:

| Member | Granted role | Grantor | ADMIN | INHERIT | SET |
|---|---|---|---:|---:|---:|
| `supabase_etl_admin` | `pg_read_all_data` | `supabase_admin` | false | true | true |
| `supabase_read_only_user` | `pg_read_all_data` | `supabase_admin` | false | true | true |

Do not revoke either membership or change any option. Do not change
`supabase_admin`, `postgres`, or other provider-managed roles. The observed
`postgres` membership is `supabase_admin` / `ADMIN=true, INHERIT=true,
SET=true`; it must also remain unchanged. Migration 0046
validates these exact provider edges while separately proving that
application-facing roles cannot inherit or assume them. Any difference is a
stop condition; never weaken the check to proceed.

## Documentation and execution status

This runbook records the verified preflight and the controlled execution
procedure. It does **not** mean that production has been migrated. Update the
verification record only after separately authorized execution and complete
postflight evidence. No SQL, migration, deployment, or production change was
performed to prepare this document.
