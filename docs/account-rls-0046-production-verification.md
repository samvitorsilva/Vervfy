# Production verification: account RLS migration 0046

**Status: READ-ONLY PREFLIGHT CATALOG VERIFIED; migration remains unapplied.**
The catalog was inspected in a read-only transaction as
`vervfy_prod_migrator`. This procedure does not authorize or apply migration
0046.

The observed production roles include a non-superuser `postgres`, the
`LOGIN SUPERUSER` `supabase_admin`, and a non-superuser migration login. The
migration role has the reviewed `postgres` membership
(`ADMIN=false, INHERIT=true, SET=true`) plus the provider-managed
`supabase_admin` membership (`ADMIN=true, INHERIT=false, SET=false`). Provider
default ACLs for `postgres` and `supabase_admin` include table grants for
exposed roles in application schemas; no corresponding migration-login or
data-owner defaults were present. PostgreSQL applies a role's defaults to
objects created as that role, so those provider ACLs cannot affect objects
created as `vervfy_prod_migrator`. The ACL preflight therefore checks the
migration login's defaults strictly and separately checks function defaults
for `vervfy_rls_data_owner`, which 0046 uses as the function creator.

## Secure access

- Confirm in the Render dashboard that `DATABASE_URL` is configured as a secret
  for `vervfy-api`; check presence only and never reveal or copy its value.
- Alembic prefers `MIGRATION_DATABASE_URL` and falls back to `DATABASE_URL`.
  Keep the runtime `DATABASE_URL` on the web service. Supply a separate
  `MIGRATION_DATABASE_URL` to the controlled migration runner, using the
  restricted migration login; do not put that credential on the web service.
- Run these checks from an approved runner using a read-only PostgreSQL
  transaction and a secret-backed libpq service (protected service file and
  passfile) configured for the intended migration login. The identity query
  and SET capability check must run as that login, not as a different audit
  user. Do not put URLs/passwords in command arguments, shell history, logs,
  or this repository. If the login cannot read required catalog metadata, stop
  and request an approved read-only catalog view; do not grant it privileges
  for verification.
- Example connection wrapper; `vervfy-0046-audit` is a service alias, not a
  credential:

  ```sh
  psql -X -v ON_ERROR_STOP=1 "service=vervfy-0046-audit"
  ```

- Before connecting, confirm in the release artifact that there is one
  Alembic head, the chain has 46 revisions, and
  `0046_account_rls_remediation` has parent `0045_recording_upload_recovery`.
  The database must be at 0045 for preflight. If it is already at 0046, run
  only postflight; do not reapply the migration.

## Preflight

Run as the intended migration login so `current_user` identifies the login
whose membership is being checked. Execute only these read-only statements:
Every prerequisite must pass before invoking Alembic; 0046 completes its
preflight before its first grant or table-policy mutation.

```sql
BEGIN READ ONLY;

-- Require current_schema=public, current_user=session_user, LOGIN,
-- NOSUPERUSER, NOBYPASSRLS, and database CREATE for CREATE SCHEMA.
SELECT current_database() AS database_name,
       current_schema() AS current_schema,
       session_user,
       current_user,
       r.rolcanlogin,
       r.rolsuper,
       r.rolbypassrls,
       pg_catalog.has_database_privilege(
           current_user, current_database(), 'CREATE'
       ) AS can_create_schema
FROM pg_catalog.pg_roles AS r
WHERE r.rolname = current_user;

-- All listed roles must exist. Compare attributes to the requirements below.
WITH required(role_name) AS (
    VALUES
        (current_user::text),
        ('postgres'),
        ('app_runtime'),
        ('google_auth_lookup'),
        ('vervfy_identity_lookup_owner'),
        ('vervfy_identity_lookup'),
        ('vervfy_rls_data_owner'),
        ('vervfy_storage_lifecycle_owner'),
        ('vervfy_storage_cleanup'),
        ('storage_cleanup_worker'),
        ('anon'),
        ('authenticated'),
        ('service_role')
)
SELECT required.role_name,
       r.rolname IS NOT NULL AS role_exists,
       r.rolcanlogin,
       r.rolinherit,
       r.rolsuper,
       r.rolbypassrls,
       r.rolcreatedb,
       r.rolcreaterole,
       r.rolreplication
FROM required
LEFT JOIN pg_catalog.pg_roles AS r ON r.rolname = required.role_name
ORDER BY required.role_name;

-- For app_runtime, only this optional Supabase-managed edge is allowed:
-- app_runtime granted to postgres by supabase_admin with ADMIN true,
-- INHERIT false, SET false. No outgoing app_runtime memberships are allowed.
-- The data-owner memberships are checked below.
SELECT grantor.rolname AS grantor,
       granted.rolname AS granted_role,
       member.rolname AS member_role,
       m.admin_option,
       m.inherit_option,
       m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = m.grantor
JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid = m.member
WHERE granted.rolname = 'app_runtime'
   OR member.rolname = 'app_runtime'
ORDER BY granted.rolname, member.rolname;

-- Must return true. This checks SET ROLE capability without issuing SET ROLE.
SELECT current_user AS migration_login,
       pg_catalog.pg_has_role(
           current_user, 'vervfy_rls_data_owner', 'SET'
       ) AS can_set_data_owner;

-- Expect the explicit edge:
-- vervfy_rls_data_owner granted to current_user by postgres;
-- admin=false, inherit=false, set=true.
-- The migration also permits the Supabase-managed edge, when present and
-- both postgres and supabase_admin exist:
-- vervfy_rls_data_owner granted to postgres by supabase_admin;
-- admin=true, inherit=false, set=false.
-- No other direct owner edges are allowed, and the owner role itself must
-- not be a member of any other role.
SELECT grantor.rolname AS grantor,
       granted.rolname AS granted_role,
       member.rolname AS member_role,
       m.admin_option,
       m.inherit_option,
       m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = m.grantor
JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid = m.member
WHERE granted.rolname = 'vervfy_rls_data_owner'
   OR member.rolname = 'vervfy_rls_data_owner'
ORDER BY granted.rolname, member.rolname;

-- Must return no rows: no other non-superuser role can access the owner.
SELECT r.rolname
FROM pg_catalog.pg_roles AS r
JOIN pg_catalog.pg_roles AS owner_role
  ON owner_role.rolname = 'vervfy_rls_data_owner'
WHERE r.rolname NOT IN ('postgres', current_user, owner_role.rolname)
  AND NOT r.rolsuper
  AND pg_catalog.pg_has_role(r.oid, owner_role.oid, 'MEMBER')
LIMIT 1;

-- Must return no rows: 0046 fails closed on any custom function defaults for
-- the role that will own its SECURITY DEFINER functions.
SELECT pg_catalog.pg_get_userbyid(d.defaclrole) AS default_owner,
       n.nspname AS schema_name,
       COALESCE(grantee.rolname, 'PUBLIC') AS grantee,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_default_acl AS d
LEFT JOIN pg_catalog.pg_namespace AS n ON n.oid = d.defaclnamespace
CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) AS acl
LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
WHERE d.defaclrole = 'vervfy_rls_data_owner'::pg_catalog.regrole
  AND d.defaclobjtype = 'f'
ORDER BY schema_name, grantee, acl.privilege_type;

-- Must return no rows: no relevant table defaults may be reachable by anon,
-- authenticated, or service_role, directly, through PUBLIC, or through
-- inherited/SET ROLE memberships.
-- Table defaults are scoped to the role that creates the object. 0046 creates
-- or alters table objects as current_user; provider-owned postgres and
-- supabase_admin defaults do not apply to those objects. The migration login
-- is separately forbidden from SET ROLE/inheriting either provider role.
SELECT pg_catalog.pg_get_userbyid(d.defaclrole) AS owner,
       COALESCE(n.nspname, '<global>') AS schema_name,
       CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
            ELSE COALESCE(grantee.rolname, '<missing role>') END AS grantee,
       COALESCE(grantor.rolname, '<missing grantor>') AS grantor,
       acl.privilege_type,
       acl.is_grantable AS grant_option,
       exposed.role_name AS exposed_role
FROM pg_catalog.pg_default_acl AS d
LEFT JOIN pg_catalog.pg_namespace AS n ON n.oid = d.defaclnamespace
CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) AS acl
LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = acl.grantor
CROSS JOIN LATERAL (
    VALUES ('anon'), ('authenticated'), ('service_role')
) AS exposed(role_name)
WHERE d.defaclobjtype = 'r'
  AND d.defaclrole = current_user::pg_catalog.regrole
  AND (
      d.defaclnamespace = 0
      OR n.nspname IN ('public', 'storage', 'graphql', 'graphql_public')
  )
  AND CASE
      WHEN acl.grantee = 0 THEN TRUE
      ELSE acl.grantee = exposed.role_name::pg_catalog.regrole
        OR pg_catalog.pg_has_role(exposed.role_name, acl.grantee, 'USAGE')
        OR pg_catalog.pg_has_role(exposed.role_name, acl.grantee, 'SET')
  END
ORDER BY owner, schema_name, exposed_role, grantee, grantor, acl.privilege_type;

-- public must exist; vervfy_rls must not exist before 0046.
SELECT n.nspname,
       pg_catalog.pg_get_userbyid(n.nspowner) AS owner,
       n.nspacl
FROM pg_catalog.pg_namespace AS n
WHERE n.nspname IN ('public', 'vervfy_rls')
ORDER BY n.nspname;

-- Expected: all four booleans are true. The migration login needs database
-- CREATE and public USAGE. app_runtime and the data owner need effective
-- public USAGE; 0046 does not grant public-schema privileges.
SELECT pg_catalog.has_database_privilege(
           current_user, current_database(), 'CREATE'
       ) AS can_create_private_schema,
       pg_catalog.has_schema_privilege(
           current_user, 'public', 'USAGE'
       ) AS can_use_public,
       pg_catalog.has_schema_privilege(
           'app_runtime', 'public', 'USAGE'
       ) AS runtime_can_use_public,
       pg_catalog.has_schema_privilege(
           'vervfy_rls_data_owner', 'public', 'USAGE'
       ) AS owner_can_use_public;

-- Inspect ACL grantors and the source when reviewing effective schema
-- privileges. The recorded grantor is evidence, not proof of intent.
SELECT pg_catalog.pg_get_userbyid(n.nspowner) AS schema_owner,
       n.nspacl IS NULL AS uses_catalog_default_acl,
       COALESCE(r.rolname, 'PUBLIC') AS grantee,
       COALESCE(grantor.rolname, '<missing grantor>') AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_namespace AS n
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(n.nspacl, pg_catalog.acldefault('n'::"char", n.nspowner))
) AS acl
LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = acl.grantee
LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = acl.grantor
WHERE n.nspname = 'public'
ORDER BY grantee, acl.privilege_type;

-- 0046 does not revoke CREATE on public. Its preflight and postflight reject
-- PUBLIC CREATE and effective CREATE for these application-facing roles.
-- They also reject any other non-superuser role except current_user and the
-- schema owner. Report migration-login CREATE separately.
WITH principals(role_name, principal_type) AS (
    VALUES
        (current_user::text, 'migration_login'),
        ('app_runtime', 'runtime'),
        ('google_auth_lookup', 'runtime'),
        ('vervfy_identity_lookup_owner', 'capability_owner'),
        ('vervfy_identity_lookup', 'capability'),
        ('vervfy_rls_data_owner', 'data_owner'),
        ('vervfy_storage_lifecycle_owner', 'storage_owner'),
        ('vervfy_storage_cleanup', 'capability'),
        ('storage_cleanup_worker', 'runtime'),
        ('anon', 'data_api'),
        ('authenticated', 'data_api'),
        ('service_role', 'data_api')
)
SELECT role_name,
       principal_type,
       pg_catalog.has_schema_privilege(
           role_name, 'public', 'USAGE'
       ) AS can_use,
       pg_catalog.has_schema_privilege(
           role_name, 'public', 'CREATE'
       ) AS can_create
FROM principals
ORDER BY principal_type, role_name;

-- vervfy_storage_lifecycle_owner is a NOLOGIN, NOINHERIT capability role.
-- Its only expected incoming membership is migration_login -> lifecycle owner
-- (postgres grantor, SET only); it must not hold memberships itself. This
-- exact graph check runs in preflight because the role receives users.id SELECT.
SELECT rolcanlogin, rolinherit, rolsuper, rolbypassrls, rolcreatedb,
       rolcreaterole, rolreplication
FROM pg_catalog.pg_roles
WHERE rolname = 'vervfy_storage_lifecycle_owner';

SELECT granted.rolname AS granted_role,
       member.rolname AS member_role,
       grantor.rolname AS grantor,
       m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid = m.member
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = m.grantor
WHERE m.roleid = 'vervfy_storage_lifecycle_owner'::regrole
   OR m.member = 'vervfy_storage_lifecycle_owner'::regrole
ORDER BY granted_role, member_role;

-- Run the role-attribute and membership diagnostics again after 0046. Its
-- postflight rechecks app_runtime, data-owner, and lifecycle-owner graphs so
-- unexpected membership changes cannot be hidden by correct direct ACLs.

-- has_schema_privilege checks effective privileges, including inherited
-- role privileges. This must return no rows. Superusers are inherently
-- privileged; only current_user and the public-schema owner are exempt.
SELECT roles.rolname
FROM pg_catalog.pg_roles AS roles
CROSS JOIN pg_catalog.pg_namespace AS namespace
WHERE namespace.nspname = 'public'
  AND NOT roles.rolsuper
  AND roles.oid <> namespace.nspowner
  AND roles.oid <> current_user::regrole
  AND pg_catalog.has_schema_privilege(
      roles.oid, namespace.oid, 'CREATE'
  )
ORDER BY roles.rolname;

-- Must return no rows. 0046 checks every non-superuser role, including
-- NOLOGIN roles, for transitive SET-only paths as well as effective
-- privileges. Review application-facing superusers separately: they are
-- inherently privileged and are not candidates in this SET-path query.
-- Only `supabase_admin` is an approved superuser; 0046 explicitly requires it
-- to exist as LOGIN SUPERUSER and rejects `postgres` or any other superuser.
-- Compare direct-login roles with application secrets: supabase_admin must
-- never be an application runtime credential.
SELECT rolname, rolcanlogin, rolsuper
FROM pg_catalog.pg_roles
WHERE rolsuper AND rolcanlogin
ORDER BY rolname;

SELECT rolcanlogin, rolsuper
FROM pg_catalog.pg_roles
WHERE rolname = 'supabase_admin';

WITH checked_roles AS (
    SELECT roles.oid, roles.rolname
    FROM pg_catalog.pg_roles AS roles
    WHERE NOT roles.rolsuper
      AND roles.oid <> current_user::regrole
),
public_schema AS (
    SELECT oid, nspowner
    FROM pg_catalog.pg_namespace
    WHERE nspname = 'public'
),
create_holders AS (
    SELECT roles.oid, roles.rolname, roles.rolsuper,
           roles.oid = public_schema.nspowner AS is_schema_owner,
           roles.rolname = current_user AS is_migration_login
    FROM pg_catalog.pg_roles AS roles
    CROSS JOIN public_schema
    WHERE pg_catalog.has_schema_privilege(
              roles.oid, public_schema.oid, 'CREATE'
          )
       OR roles.rolsuper
       OR roles.oid = public_schema.nspowner
       OR roles.rolname = current_user
)
SELECT checked_roles.rolname AS checked_role,
       create_holders.rolname AS role_with_create,
       create_holders.is_schema_owner,
       create_holders.is_migration_login,
       create_holders.rolsuper
FROM checked_roles
CROSS JOIN create_holders
WHERE checked_roles.oid <> create_holders.oid
  AND pg_catalog.pg_has_role(
      checked_roles.oid, create_holders.oid, 'SET'
  )
ORDER BY checked_roles.rolname, role_with_create;

-- The staging fixture explicitly REVOKEs ALL ON SCHEMA public FROM PUBLIC.
-- test_sequences_are_scoped_and_only_usage_is_granted therefore validates
-- that fixture, not removal of production/default CREATE grants by 0046.
-- test_account_rls_rejects_public_schema_create_privileges covers PUBLIC,
-- direct and inherited CREATE, and direct/transitive SET paths through NOLOGIN
-- roles for the migration's fail-closed checks.

-- 0046 needs database CREATE to create vervfy_rls and public USAGE for the
-- migration login. The data owner must already have effective public USAGE;
-- 0046 does not grant it and does not need public-schema CREATE.
-- Keep any broader migration-login DDL privilege separate from app_runtime.

-- Require all five tables, migration-login ownership, and RLS/FORCE RLS off.
WITH expected(table_name) AS (
    VALUES
        ('users'),
        ('artist_images'),
        ('track_cover_cache'),
        ('auth_sessions'),
        ('alembic_version')
)
SELECT expected.table_name,
       c.oid IS NOT NULL AS table_exists,
       pg_catalog.pg_get_userbyid(c.relowner) AS owner,
       c.relkind,
       c.relrowsecurity,
       c.relforcerowsecurity
FROM expected
LEFT JOIN pg_catalog.pg_class AS c
  ON c.relnamespace = pg_catalog.to_regnamespace('public')
 AND c.relname = expected.table_name
ORDER BY expected.table_name;

-- Every target must have relkind r (ordinary table) or p (partitioned table).
-- Views and other relation kinds would otherwise fail later at ALTER TABLE.

-- Must return no rows: no pre-existing policies on target tables.
SELECT c.relname AS table_name, p.polname
FROM pg_catalog.pg_policy AS p
JOIN pg_catalog.pg_class AS c ON c.oid = p.polrelid
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
ORDER BY c.relname, p.polname;

-- Expect only users.id SELECT to vervfy_storage_lifecycle_owner, not grantable.
SELECT c.relname AS table_name,
       a.attname AS column_name,
       COALESCE(r.rolname, 'PUBLIC') AS grantee,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) AS acl
LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = acl.grantee
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND a.attacl IS NOT NULL
ORDER BY c.relname, a.attname, grantee, acl.privilege_type;

-- Existing direct table grantees must be limited to PUBLIC, app_runtime,
-- current_user, anon, authenticated, and service_role. postgres is not
-- exempted based on its name or assumed superuser status.
SELECT c.relname AS table_name,
       COALESCE(r.rolname, 'PUBLIC') AS grantee,
       pg_catalog.pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_class AS c
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(c.relacl, pg_catalog.acldefault('r'::"char", c.relowner))
) AS acl
LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = acl.grantee
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
  AND acl.grantee <> c.relowner
ORDER BY c.relname, grantee, acl.privilege_type;

-- Postflight must contain exactly these non-owner grants (all without grant
-- option, recorded as granted by current_user). PUBLIC, postgres, and every
-- other unlisted grantee must be absent:
-- users: app_runtime SELECT/INSERT/UPDATE/DELETE; data owner SELECT.
-- artist_images and track_cover_cache: data owner SELECT/INSERT/UPDATE.
-- auth_sessions: app_runtime SELECT/INSERT/DELETE.
-- alembic_version: none.

-- Must return no rows: only current_user may SET ROLE to the protected-table
-- owner. This prevents an application role from inheriting its table-owner
-- privileges through an indirect membership path.
SELECT roles.rolname
FROM pg_catalog.pg_roles AS roles
WHERE roles.oid <> current_user::regrole
  AND NOT roles.rolsuper
  AND pg_catalog.pg_has_role(roles.oid, current_user::regrole, 'SET')
ORDER BY roles.rolname;

-- Expect exactly one row: 0045_recording_upload_recovery.
SELECT version_num FROM public.alembic_version;

-- Must return no rows before 0046; CREATE SCHEMA would otherwise fail.
SELECT n.nspname,
       p.oid::pg_catalog.regprocedure::text AS function_signature
FROM pg_catalog.pg_namespace AS n
JOIN pg_catalog.pg_proc AS p ON p.pronamespace = n.oid
WHERE n.nspname = 'vervfy_rls'
ORDER BY function_signature;

ROLLBACK;
```

Role expectations:

- The migration login is LOGIN, not superuser or BYPASSRLS, is
  `session_user`, has database CREATE, can SET ROLE to
  `vervfy_rls_data_owner`, and has the explicit owner membership shown above.
  The one reviewed migration-role edge is `vervfy_prod_migrator` granted to
  `postgres` by `postgres` with ADMIN=false, INHERIT=true, SET=true. The actual
  catalog may also contain the exact provider-managed row from `supabase_admin`
  with ADMIN=true, INHERIT=false, SET=false. Together these permit the provider
  login to switch to the migration role; no app-facing role may inherit or SET
  ROLE to the migration login.
  The only additional permitted owner edge is the exact Supabase-managed
  `postgres` edge described above, when both `postgres` and `supabase_admin`
  exist. `vervfy_rls_data_owner` itself must not be a member of another role.
- `app_runtime` is LOGIN, INHERIT, NOSUPERUSER, NOBYPASSRLS, NOCREATEDB,
  NOCREATEROLE, NOREPLICATION. It holds no memberships. Its only permitted
  incoming edge is the optional `app_runtime` granted to `postgres` by
  `supabase_admin` with `ADMIN=true`, `INHERIT=false`, `SET=false`.
  This provider-managed edge does not give `postgres` inherited or SET access
  to `app_runtime`, but its ADMIN option lets `postgres` grant or revoke
  `app_runtime` membership for other roles. Treat `postgres` as a trusted
  control-plane login; any additional or altered edge remains a blocker.
- `vervfy_rls_data_owner` is NOLOGIN, NOINHERIT, NOSUPERUSER, NOBYPASSRLS,
  NOCREATEDB, NOCREATEROLE, NOREPLICATION.
- `supabase_admin` is the only explicitly reviewed SUPERUSER and must be LOGIN.
  Provider table defaults do not affect tables created as the migration login;
  the exposed-role default check remains strict for `current_user`, while
  function defaults are checked for `vervfy_rls_data_owner` because 0046
  creates its SECURITY DEFINER functions under that role.
- `postgres`, `vervfy_storage_lifecycle_owner`, `anon`, `authenticated`,
  `service_role`, `google_auth_lookup`, `vervfy_identity_lookup_owner`,
  `vervfy_identity_lookup`, `vervfy_storage_cleanup`, and
  `storage_cleanup_worker` must exist because 0046 checks their effective
  `public.CREATE` privileges.

## Postflight

Run only after an authorized migration. Require one Alembic row with
`0046_account_rls_remediation`.

```sql
BEGIN READ ONLY;

SELECT version_num FROM public.alembic_version;

-- All five tables remain migration-login-owned with RLS and FORCE RLS on.
SELECT c.relname,
       pg_catalog.pg_get_userbyid(c.relowner) AS owner,
       c.relrowsecurity,
       c.relforcerowsecurity
FROM pg_catalog.pg_class AS c
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
ORDER BY c.relname;

-- Runtime privileges: users CRUD; auth_sessions SELECT/INSERT/DELETE only;
-- no app_runtime access to the other three tables.
-- Lifecycle role has no table-level privilege; its users.id column grant is
-- checked separately below. anon/authenticated/service_role have no privilege.
WITH targets(table_name) AS (
    VALUES
        ('users'),
        ('artist_images'),
        ('track_cover_cache'),
        ('auth_sessions'),
        ('alembic_version')
),
roles(role_name) AS (
    VALUES
        ('app_runtime'),
        ('anon'),
        ('authenticated'),
        ('service_role'),
        ('vervfy_storage_lifecycle_owner')
)
SELECT roles.role_name,
       targets.table_name,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'SELECT'
       ) AS can_select,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'INSERT'
       ) AS can_insert,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'UPDATE'
       ) AS can_update,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'DELETE'
       ) AS can_delete,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'TRUNCATE'
       ) AS can_truncate,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'REFERENCES'
       ) AS can_reference,
       pg_catalog.has_table_privilege(
           roles.role_name, format('%I.%I', 'public', targets.table_name), 'TRIGGER'
       ) AS can_trigger
FROM roles
CROSS JOIN targets
ORDER BY roles.role_name, targets.table_name;

-- Must return no rows: 0046 removes every direct table ACL granted to PUBLIC.
SELECT c.relname AS table_name,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_class AS c
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(c.relacl, pg_catalog.acldefault('r'::"char", c.relowner))
) AS acl
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
  AND acl.grantee = 0
ORDER BY c.relname, acl.privilege_type;

-- Must return no rows: 0046 also verifies that no relevant table default ACL
-- is reachable by anon, authenticated, or service_role. Keep this check
-- alongside direct object ACLs.
SELECT pg_catalog.pg_get_userbyid(d.defaclrole) AS owner,
       COALESCE(n.nspname, '<global>') AS schema_name,
       CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
            ELSE COALESCE(grantee.rolname, '<missing role>') END AS grantee,
       COALESCE(grantor.rolname, '<missing grantor>') AS grantor,
       acl.privilege_type,
       acl.is_grantable AS grant_option,
       exposed.role_name AS exposed_role
FROM pg_catalog.pg_default_acl AS d
LEFT JOIN pg_catalog.pg_namespace AS n ON n.oid = d.defaclnamespace
CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) AS acl
LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = acl.grantor
CROSS JOIN LATERAL (
    VALUES ('anon'), ('authenticated'), ('service_role')
) AS exposed(role_name)
WHERE d.defaclobjtype = 'r'
  AND d.defaclrole IN (
      'vervfy_prod_migrator'::pg_catalog.regrole,
      'vervfy_rls_data_owner'::pg_catalog.regrole,
      'postgres'::pg_catalog.regrole,
      'supabase_admin'::pg_catalog.regrole
  )
  AND (
      d.defaclnamespace = 0
      OR n.nspname IN ('public', 'storage', 'graphql', 'graphql_public')
  )
  AND CASE
      WHEN acl.grantee = 0 THEN TRUE
      ELSE acl.grantee = exposed.role_name::pg_catalog.regrole
        OR pg_catalog.pg_has_role(exposed.role_name, acl.grantee, 'USAGE')
        OR pg_catalog.pg_has_role(exposed.role_name, acl.grantee, 'SET')
  END
ORDER BY owner, schema_name, exposed_role, grantee, grantor, acl.privilege_type;

-- The data owner needs SELECT on users and SELECT/INSERT/UPDATE on the two
-- caches only; it must not access auth_sessions or alembic_version. All other
-- listed privileges must be false.
WITH targets(table_name) AS (
    VALUES
        ('users'),
        ('artist_images'),
        ('track_cover_cache'),
        ('auth_sessions'),
        ('alembic_version')
)
SELECT targets.table_name,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'SELECT'
       ) AS can_select,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'INSERT'
       ) AS can_insert,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'UPDATE'
       ) AS can_update,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'DELETE'
       ) AS can_delete,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'TRUNCATE'
       ) AS can_truncate,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'REFERENCES'
       ) AS can_reference,
       pg_catalog.has_table_privilege(
           'vervfy_rls_data_owner',
           format('%I.%I', 'public', targets.table_name), 'TRIGGER'
       ) AS can_trigger
FROM targets
ORDER BY targets.table_name;

-- The lifecycle role has only the reviewed column-level SELECT on users.id,
-- not table-level access. This column ACL must remain unchanged.
SELECT c.relname AS table_name,
       a.attname AS column_name,
       COALESCE(r.rolname, 'PUBLIC') AS grantee,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) AS acl
LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = acl.grantee
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND a.attacl IS NOT NULL
ORDER BY c.relname, a.attname, grantee, acl.privilege_type;

-- Effective lifecycle-role column access, including inherited grants.
-- Expect exactly users.id SELECT; lifecycle table-level rights are false above.
SELECT c.relname AS table_name,
       a.attname AS column_name,
       privileges.privilege
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES'))
    AS privileges(privilege)
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND pg_catalog.has_column_privilege(
      'vervfy_storage_lifecycle_owner', c.oid, a.attnum,
      privileges.privilege
  )
ORDER BY c.relname, a.attname, privileges.privilege;

-- Expect 14 policies. Compare each command, role, USING and CHECK expression
-- with _create_policies() in 0046. Expected definitions:
-- users_migration_access: ALL to migration login; USING true, CHECK true.
-- users_data_owner_access: ALL to data owner; USING true, CHECK true.
-- artist_images_migration_access: ALL to migration login; USING true, CHECK true.
-- artist_images_data_owner_access: ALL to data owner; USING true, CHECK true.
-- track_cover_cache_migration_access: ALL to migration login; USING true, CHECK true.
-- track_cover_cache_data_owner_access: ALL to data owner; USING true, CHECK true.
-- auth_sessions_migration_access: ALL to migration login; USING true, CHECK true.
-- auth_sessions_data_owner_access: ALL to data owner; USING true, CHECK true.
-- alembic_version_migration_access: ALL to migration login; USING true, CHECK true.
-- users_tenant_access: ALL to app_runtime; USING and CHECK
--   id=current_setting('app.current_user_id',true).
-- users_storage_identity_access: SELECT to lifecycle owner; USING true.
-- auth_sessions_tenant_read: SELECT to app_runtime; USING
--   user_id=current_setting('app.current_user_id',true) AND
--   id=current_setting('app.current_session_id',true).
-- auth_sessions_tenant_insert: INSERT to app_runtime; CHECK
--   user_id=current_setting('app.current_user_id',true).
-- auth_sessions_tenant_delete: DELETE to app_runtime; USING
--   user_id=current_setting('app.current_user_id',true) OR
--   id=current_setting('app.current_session_id',true).
SELECT c.relname AS table_name,
       p.polname,
       CASE p.polcmd
           WHEN 'r' THEN 'SELECT'
           WHEN 'a' THEN 'INSERT'
           WHEN 'w' THEN 'UPDATE'
           WHEN 'd' THEN 'DELETE'
           WHEN '*' THEN 'ALL'
       END AS command,
       p.polpermissive,
       ARRAY(
           SELECT COALESCE(r.rolname, 'PUBLIC')
           FROM unnest(p.polroles) AS assigned(role_oid)
           LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = assigned.role_oid
           ORDER BY 1
       ) AS roles,
       pg_catalog.pg_get_expr(p.polqual, p.polrelid) AS using_expression,
       pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid) AS check_expression
FROM pg_catalog.pg_policy AS p
JOIN pg_catalog.pg_class AS c ON c.oid = p.polrelid
WHERE c.relnamespace = pg_catalog.to_regnamespace('public')
  AND c.relname IN (
      'users', 'artist_images', 'track_cover_cache',
      'auth_sessions', 'alembic_version'
  )
ORDER BY c.relname, p.polname;

-- app_runtime and the data owner: USAGE only; exposed roles: neither.
SELECT role_name,
       pg_catalog.has_schema_privilege(
           role_name, 'vervfy_rls', 'USAGE'
       ) AS can_use,
       pg_catalog.has_schema_privilege(
           role_name, 'vervfy_rls', 'CREATE'
       ) AS can_create
FROM (
    VALUES
        ('app_runtime'),
        ('anon'),
        ('authenticated'),
        ('service_role'),
        ('vervfy_rls_data_owner')
) AS roles(role_name)
ORDER BY role_name;

-- Must return no rows: no other non-superuser role can use or create in
-- vervfy_rls. This includes privileges inherited through role memberships.
SELECT roles.rolname,
       pg_catalog.has_schema_privilege(roles.oid, 'vervfy_rls', 'USAGE') AS can_use,
       pg_catalog.has_schema_privilege(roles.oid, 'vervfy_rls', 'CREATE') AS can_create
FROM pg_catalog.pg_roles AS roles
WHERE NOT roles.rolsuper
  AND roles.rolname <> current_user
  AND roles.rolname <> 'app_runtime'
  AND roles.rolname <> 'vervfy_rls_data_owner'
  -- PostgreSQL grants these built-in roles implicit schema USAGE. Their
  -- actual member paths remain checked by this query and the SET query below.
  AND roles.rolname NOT IN ('pg_read_all_data', 'pg_write_all_data')
  AND (
      pg_catalog.has_schema_privilege(roles.oid, 'vervfy_rls', 'USAGE')
      OR pg_catalog.has_schema_privilege(roles.oid, 'vervfy_rls', 'CREATE')
  )
ORDER BY roles.rolname;

-- Must return no rows: no non-superuser role can SET ROLE to a private-schema
-- access holder. Superusers are inherently privileged and reviewed separately.
WITH checked_roles AS (
    SELECT oid, rolname
    FROM pg_catalog.pg_roles
    WHERE NOT rolsuper
      AND rolname <> current_user
      AND rolname <> 'app_runtime'
      AND rolname <> 'vervfy_rls_data_owner'
      AND rolname NOT IN ('pg_read_all_data', 'pg_write_all_data')
),
access_holders AS (
    SELECT roles.oid, roles.rolname
    FROM pg_catalog.pg_roles AS roles
    JOIN pg_catalog.pg_namespace AS n
      ON n.nspname = 'vervfy_rls'
    WHERE roles.rolsuper
       OR roles.oid = n.nspowner
       OR pg_catalog.has_schema_privilege(roles.oid, n.oid, 'USAGE')
       OR pg_catalog.has_schema_privilege(roles.oid, n.oid, 'CREATE')
)
SELECT checked_roles.rolname AS checked_role,
       access_holders.rolname AS role_with_schema_access
FROM checked_roles
CROSS JOIN access_holders
WHERE checked_roles.oid <> access_holders.oid
  AND pg_catalog.pg_has_role(
      checked_roles.oid, access_holders.oid, 'SET'
  )
ORDER BY checked_role, role_with_schema_access;

-- 0046 leaves public schema ACLs unchanged but verifies effective CREATE
-- privileges in preflight and postflight. app_runtime and the data owner
-- must have USAGE; verify role-specific CREATE is false.
WITH principals(role_name) AS (
    VALUES
        ('app_runtime'),
        ('google_auth_lookup'),
        ('vervfy_identity_lookup_owner'),
        ('vervfy_identity_lookup'),
        ('vervfy_rls_data_owner'),
        ('vervfy_storage_lifecycle_owner'),
        ('vervfy_storage_cleanup'),
        ('storage_cleanup_worker'),
        ('anon'),
        ('authenticated'),
        ('service_role')
)
SELECT role_name,
       pg_catalog.has_schema_privilege(
           role_name, 'public', 'USAGE'
       ) AS can_use,
       pg_catalog.has_schema_privilege(
           role_name, 'public', 'CREATE'
       ) AS can_create
FROM principals
ORDER BY role_name;

-- 0046 requires effective USAGE for the data owner but does not grant it.
-- It does not revoke CREATE, but its preflight and postflight require the
-- data owner to have no effective CREATE privilege there.
SELECT pg_catalog.has_schema_privilege(
           'vervfy_rls_data_owner', 'public', 'USAGE'
       ) AS owner_public_usage,
       pg_catalog.has_schema_privilege(
           'vervfy_rls_data_owner', 'public', 'CREATE'
       ) AS owner_public_create;

-- The schema owner must be current_user. No PUBLIC ACL is expected. Only
-- current_user (the schema owner), app_runtime USAGE, and data owner USAGE
-- should appear in the ACL output; the owner retains CREATE through ownership
-- and the data owner must not.
SELECT n.nspname,
       pg_catalog.pg_get_userbyid(n.nspowner) AS schema_owner,
       n.nspowner = current_user::regrole AS owned_by_migration_login
FROM pg_catalog.pg_namespace AS n
WHERE n.nspname = 'vervfy_rls';

SELECT COALESCE(r.rolname, 'PUBLIC') AS grantee,
       pg_catalog.pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_namespace AS n
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(n.nspacl, pg_catalog.acldefault('n'::"char", n.nspowner))
) AS acl
LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = acl.grantee
WHERE n.nspname = 'vervfy_rls'
ORDER BY grantee, acl.privilege_type;

-- Postflight expects only app_runtime USAGE and data-owner USAGE, each
-- granted by current_user without grant option; PUBLIC and all other
-- non-owner ACL entries must be absent.

-- Compare actual function OIDs to this exact seven-signature set.
WITH expected(signature) AS (
    VALUES
        ('vervfy_rls.lookup_user_for_login(text)'::text),
        ('vervfy_rls.password_reset_account(text)'),
        ('vervfy_rls.email_in_use(text,text)'),
        ('vervfy_rls.count_users()'),
        ('vervfy_rls.artist_images_for_names(text[])'),
        ('vervfy_rls.save_artist_image(text,text,text,text,text,timestamptz)'),
        ('vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamptz)')
),
resolved AS (
    SELECT signature,
           pg_catalog.to_regprocedure(signature)::oid AS function_oid
    FROM expected
),
actual AS (
    SELECT p.oid,
           p.oid::pg_catalog.regprocedure::text AS signature
    FROM pg_catalog.pg_proc AS p
    WHERE p.pronamespace = pg_catalog.to_regnamespace('vervfy_rls')
)
SELECT 'expected' AS source, signature, function_oid::text AS function_oid
FROM resolved
UNION ALL
SELECT 'actual', signature, oid::text
FROM actual
ORDER BY source, signature;

-- Retain the SECURITY DEFINER, ownership, search_path and effective EXECUTE
-- checks. The exact ACL assertion below additionally catches unknown roles.
SELECT p.oid::pg_catalog.regprocedure::text AS signature,
       pg_catalog.pg_get_userbyid(p.proowner) AS owner,
       p.prosecdef,
       p.proconfig,
       pg_catalog.pg_get_function_result(p.oid) AS result,
       p.proretset,
       p.provolatile,
       l.lanname AS language,
       pg_catalog.has_function_privilege('app_runtime', p.oid, 'EXECUTE')
           AS runtime_execute,
       pg_catalog.has_function_privilege('anon', p.oid, 'EXECUTE')
           AS anon_execute,
       pg_catalog.has_function_privilege('authenticated', p.oid, 'EXECUTE')
           AS authenticated_execute,
       pg_catalog.has_function_privilege('service_role', p.oid, 'EXECUTE')
           AS service_execute,
       EXISTS (
           SELECT 1
           FROM pg_catalog.aclexplode(
               COALESCE(
                   p.proacl,
                   pg_catalog.acldefault('f'::"char", p.proowner)
               )
           ) AS acl
           WHERE acl.grantee = 0
             AND acl.privilege_type = 'EXECUTE'
       ) AS public_execute
FROM pg_catalog.pg_proc AS p
JOIN pg_catalog.pg_language AS l ON l.oid = p.prolang
WHERE p.pronamespace = pg_catalog.to_regnamespace('vervfy_rls')
ORDER BY signature;

-- Inspect the exact stored source for every SECURITY DEFINER function.
-- Match each result type, set-returning flag, volatility, language and body
-- to 0046. Bodies must use schema-qualified public relations and contain no
-- dynamic EXECUTE; artist-image reads reject batches over 500 entries.
SELECT p.oid::pg_catalog.regprocedure::text AS signature,
       l.lanname AS language,
       p.prosrc AS stored_body,
       pg_catalog.pg_get_functiondef(p.oid) AS complete_definition
FROM pg_catalog.pg_proc AS p
JOIN pg_catalog.pg_language AS l ON l.oid = p.prolang
WHERE p.pronamespace = pg_catalog.to_regnamespace('vervfy_rls')
ORDER BY signature;

-- Require exactly two direct ACL entries per function:
-- owner EXECUTE and app_runtime EXECUTE, both granted by the owner and
-- neither grantable. Any extra grantee, including PUBLIC, fails exact_acl.
WITH acl_rows AS (
    SELECT p.oid AS function_oid,
           p.proowner,
           a.grantee,
           a.grantor,
           a.privilege_type,
           a.is_grantable
    FROM pg_catalog.pg_proc AS p
    CROSS JOIN LATERAL pg_catalog.aclexplode(
        COALESCE(
            p.proacl,
            pg_catalog.acldefault('f'::"char", p.proowner)
        )
    ) AS a
    WHERE p.pronamespace = pg_catalog.to_regnamespace('vervfy_rls')
),
acl_summary AS (
    SELECT function_oid,
           count(*) AS entry_count,
           count(*) FILTER (WHERE grantee = proowner) AS owner_entries,
           count(*) FILTER (
               WHERE grantee = 'app_runtime'::pg_catalog.regrole::oid
           ) AS runtime_entries,
           bool_and(
               privilege_type = 'EXECUTE'
               AND grantee IN (
                   proowner,
                   'app_runtime'::pg_catalog.regrole::oid
               )
               AND grantor = proowner
               AND NOT is_grantable
           ) AS all_entries_expected,
           array_agg(
               pg_catalog.format(
                   '%s granted by %s: %s%s',
                   COALESCE(grantee_role.rolname, 'PUBLIC'),
                   grantor_role.rolname,
                   privilege_type,
                   CASE WHEN is_grantable
                       THEN ' WITH GRANT OPTION'
                       ELSE ''
                   END
               )
               ORDER BY COALESCE(grantee_role.rolname, 'PUBLIC')
           ) AS actual_acl
    FROM acl_rows AS a
    LEFT JOIN pg_catalog.pg_roles AS grantee_role
        ON grantee_role.oid = a.grantee
    LEFT JOIN pg_catalog.pg_roles AS grantor_role
        ON grantor_role.oid = a.grantor
    GROUP BY function_oid
)
SELECT p.oid::pg_catalog.regprocedure::text AS signature,
       s.entry_count,
       s.owner_entries,
       s.runtime_entries,
       s.all_entries_expected,
       (
           s.entry_count = 2
           AND s.owner_entries = 1
           AND s.runtime_entries = 1
           AND s.all_entries_expected
       ) AS exact_acl,
       s.actual_acl
FROM pg_catalog.pg_proc AS p
JOIN acl_summary AS s ON s.function_oid = p.oid
WHERE p.pronamespace = pg_catalog.to_regnamespace('vervfy_rls')
ORDER BY signature;

ROLLBACK;
```

Expected postflight function signatures:

- `vervfy_rls.lookup_user_for_login(text)`
- `vervfy_rls.password_reset_account(text)`
- `vervfy_rls.email_in_use(text,text)`
- `vervfy_rls.count_users()`
- `vervfy_rls.artist_images_for_names(text[])`
- `vervfy_rls.save_artist_image(text,text,text,text,text,timestamptz)`
- `vervfy_rls.save_track_cover(text,text,text,text,text,text,timestamptz)`

Each must be owned by `vervfy_rls_data_owner`, be SECURITY DEFINER, pin
`search_path=pg_catalog,pg_temp`, and grant EXECUTE effectively to
`app_runtime` only among the checked roles. The direct ACL must have exactly
the two entries specified by `exact_acl`. Custom function defaults for
`vervfy_rls_data_owner` can add ACLs; review them in preflight and stop if
postflight contains unexpected grantees.

## Remediating a `public.CREATE` preflight blocker

The following diagnostic is read-only and intentionally does not remediate
anything. Production verification remains **PENDING**; do not connect or run it
without the access controls in this document. It identifies the recorded
grantor and ACL source, effective role privileges, and role-membership paths.
Catalog metadata cannot establish whether a grant was intended or
Supabase-managed; confirm that using approved provisioning records and DBA
review.

```sql
BEGIN READ ONLY;

-- Direct ACL entries. A NULL nspacl means PostgreSQL is supplying the
-- catalog default ACL; a non-NULL value is stored on this schema. Neither
-- value alone proves that Supabase or a DBA intended the grant.
SELECT n.nspname,
       pg_catalog.pg_get_userbyid(n.nspowner) AS schema_owner,
       n.nspacl IS NULL AS uses_catalog_default_acl,
       CASE
           WHEN acl.grantee = 0 THEN 'PUBLIC'
           ELSE COALESCE(grantee.rolname, '<missing role>')
       END AS grantee,
       COALESCE(grantor.rolname, '<missing grantor>') AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_namespace AS n
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(n.nspacl, pg_catalog.acldefault('n'::"char", n.nspowner))
) AS acl
LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = acl.grantor
WHERE n.nspname = 'public'
  AND acl.privilege_type = 'CREATE'
ORDER BY grantee, grantor;

-- Effective CREATE, including privileges inherited through role membership.
-- The listed runtime/capability roles are explicit 0046 no-CREATE checks.
SELECT roles.rolname,
       roles.rolcanlogin,
       roles.rolsuper,
       roles.oid = namespace.nspowner AS is_schema_owner,
       roles.rolname = current_user AS is_migration_login,
       pg_catalog.has_schema_privilege(
           roles.oid, namespace.oid, 'CREATE'
       ) AS effective_create
FROM pg_catalog.pg_roles AS roles
CROSS JOIN pg_catalog.pg_namespace AS namespace
WHERE namespace.nspname = 'public'
  AND (
      pg_catalog.has_schema_privilege(
          roles.oid, namespace.oid, 'CREATE'
      )
      OR roles.rolsuper
      OR roles.oid = namespace.nspowner
      OR roles.rolname = current_user
  )
ORDER BY roles.rolname;

-- Show recorded grantors and INHERIT/SET options along membership paths
-- from a role with a direct CREATE ACL. PUBLIC is listed by the first query.
WITH RECURSIVE direct_create AS (
    SELECT acl.grantee AS creator_oid,
           acl.grantor AS acl_grantor_oid,
           acl.is_grantable
    FROM pg_catalog.pg_namespace AS n
    CROSS JOIN LATERAL pg_catalog.aclexplode(
        COALESCE(n.nspacl, pg_catalog.acldefault('n'::"char", n.nspowner))
    ) AS acl
    WHERE n.nspname = 'public'
      AND acl.grantee <> 0
      AND acl.privilege_type = 'CREATE'
),
role_paths(
    creator_oid,
    acl_grantor_oid,
    acl_grantable,
    member_oid,
    role_path,
    membership_grantors,
    membership_edges
) AS (
    SELECT direct_create.creator_oid,
           direct_create.acl_grantor_oid,
           direct_create.is_grantable,
           direct_create.creator_oid,
           ARRAY[creator.rolname]::text[],
           ARRAY[]::text[],
           ARRAY[]::text[]
    FROM direct_create
    JOIN pg_catalog.pg_roles AS creator
      ON creator.oid = direct_create.creator_oid

    UNION ALL

    SELECT paths.creator_oid,
           paths.acl_grantor_oid,
           paths.acl_grantable,
           membership.member,
           paths.role_path || member.rolname,
           paths.membership_grantors || grantor.rolname,
           paths.membership_edges || pg_catalog.format(
               '%s -> %s (INHERIT=%s, SET=%s, ADMIN=%s)',
               granted.rolname,
               member.rolname,
               membership.inherit_option,
               membership.set_option,
               membership.admin_option
           )
    FROM role_paths AS paths
    JOIN pg_catalog.pg_auth_members AS membership
      ON membership.roleid = paths.member_oid
    JOIN pg_catalog.pg_roles AS granted
      ON granted.oid = membership.roleid
    JOIN pg_catalog.pg_roles AS member
      ON member.oid = membership.member
    JOIN pg_catalog.pg_roles AS grantor
      ON grantor.oid = membership.grantor
    WHERE (membership.inherit_option OR membership.set_option)
      AND NOT (member.rolname = ANY(paths.role_path))
)
SELECT creator.rolname AS role_with_direct_create,
       acl_grantor.rolname AS acl_grantor,
       paths.acl_grantable,
       member.rolname AS reached_member,
       paths.role_path,
       paths.membership_grantors,
       paths.membership_edges,
       pg_catalog.has_schema_privilege(
           member.oid, 'public', 'CREATE'
       ) AS member_effective_create,
       pg_catalog.pg_has_role(
           member.oid, creator.oid, 'SET'
       ) AS member_can_set_creator_role
FROM role_paths AS paths
JOIN pg_catalog.pg_roles AS creator ON creator.oid = paths.creator_oid
JOIN pg_catalog.pg_roles AS acl_grantor ON acl_grantor.oid = paths.acl_grantor_oid
JOIN pg_catalog.pg_roles AS member ON member.oid = paths.member_oid
WHERE pg_catalog.cardinality(paths.role_path) > 1
ORDER BY role_with_direct_create, reached_member, paths.role_path;

ROLLBACK;
```

**Blocker interpretation.** 0046 aborts for any `CREATE` ACL granted to
`PUBLIC`; for effective `CREATE` on the explicit role list
(`app_runtime`, `google_auth_lookup`, `vervfy_identity_lookup_owner`,
`vervfy_identity_lookup`, `vervfy_rls_data_owner`,
`vervfy_storage_lifecycle_owner`, `vervfy_storage_cleanup`,
`storage_cleanup_worker`, `anon`, `authenticated`, and `service_role`); or
for effective `CREATE` on any other non-superuser role except the migration
login and the `public` schema owner. An `INHERIT` membership path is reflected
in effective privileges. The membership query also reports `SET`-only paths:
these do not necessarily appear as inherited `has_schema_privilege` rights,
but 0046 now rejects any non-superuser role able to `SET ROLE` to a CREATE
holder. The preflight query above must return no such paths. The checker
exempts the `public` schema owner from its
all-role scan. Verify that owner is an approved DDL principal, not an
application-facing role; an unreviewed owner is a stop even if it is the only
role with CREATE. A superuser's CREATE ability is inherent;
the explicit role list still rejects a listed role that is a superuser.
Unlisted superusers are excluded from the generic scan; verify none is an
application-facing principal and stop if one is.

`grantor` is the role recorded as issuing an ACL or membership grant. It is
not proof that the grant is intentional or provider-managed. A
`supabase_admin` or `postgres` grantor, or a default-looking ACL, must still be
matched to Supabase provisioning history, approved DBA changes, and the
current role purpose. If that evidence is unavailable or ambiguous, classify
the grant as unknown and stop. Record the exact grantee, grantor, ACL source,
membership path/options, intended consumers, and the approving DBA.

| Blocker source | Narrowest candidate remediation after review | Impact and rollback |
|---|---|---|
| `PUBLIC` has `CREATE` | If no role requires PUBLIC-wide DDL, revoke only `CREATE` from `PUBLIC`; preserve `USAGE`. | Affects every role relying only on PUBLIC for schema creation. Existing objects and ordinary DML are unchanged. Rollback would restore the broad grant and may reopen the blocker. |
| Direct grant to an application/capability role | Revoke only `CREATE` from the exact role shown by the diagnostic; preserve its required `USAGE` and object privileges. | Removes schema DDL for that role. Check deployment, extension, and maintenance jobs first. Restore only that exact grant if an approved rollback is needed. |
| `CREATE` inherited through a group role | Prefer removing `CREATE` from the group only if all members can lose it; otherwise review changing/removing the specific membership edge and its `INHERIT`/`SET` options. | Revoking from a group affects all members. Changing membership can remove many inherited privileges or role-switch capability, not just `CREATE`; preserve the original grantor/options for any approved rollback. |
| Another non-superuser DDL role | If it is not the approved migration login or schema owner, move schema DDL to the approved migration identity; otherwise revoke only its direct `CREATE` after checking all dependents. | May break scripts or maintenance workflows using that login. Do not silently add an exception to the 0046 checker. |

No catalog result alone justifies a `REVOKE` or role change. **Explicit DBA
approval is required before any such statement**, including a change to
`PUBLIC`, membership, or the migration-role exception. The approval must name
the exact role/privilege or membership edge, grantor, affected consumers,
impact, rollback statement, operator, and change window. The following are
examples only; they have **not** been run and must not be copied into an
execution session without that approval:

```sql
-- DBA approval required; select only the exact, reviewed case.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM app_runtime;
```

After an approved change, rerun the read-only diagnostics and the complete
0046 preflight. If effective CREATE remains through another ACL or membership
path, stop rather than broadening the revoke. A rollback must restore only the
approved original privilege or membership options; restoring CREATE to
`PUBLIC` or an inherited group can reintroduce the blocker and must receive
fresh DBA approval.

## Stop conditions

Do not proceed if any required role is missing or has different attributes;
the migration login cannot SET ROLE to the data owner; membership grantor or
options differ; the migration login lacks database CREATE or public USAGE, or
`app_runtime` or the data owner lacks effective public USAGE; any target table
is missing, not migration-login-owned, already has RLS/policies, or has
unexpected column ACLs/table grantees; a target is not an ordinary or
partitioned table; the lifecycle-owner membership graph differs from the
reviewed graph; `vervfy_rls` already exists before the migration; function
defaults are unexpected; or the revision is not exactly 0045. 0046 fails
closed if any checked application-facing role has effective
CREATE on `public`, if any required role is missing, if any other
non-superuser role besides the migration login and schema owner has effective
CREATE, or if PUBLIC has CREATE there. Remediate such grants separately before
retrying: 0046 does not silently revoke public-schema privileges, because
revoking PUBLIC CREATE may affect other database roles that rely on it. Do not
remove CREATE from the migration login without reviewing the established
migration-role contract. After deployment, stop rollout if the revision, RLS
state, policy list, ownership, schema rights, function signatures/configuration,
or exact ACL assertion differs. 0046 is forward-only: do not retry blindly,
weaken checks, or use downgrade as recovery.

Before execution, also stop if the role `SET`-membership query returns rows,
or the `public` schema owner is not an explicitly approved DDL principal.
0046 checks every non-superuser role, including `NOLOGIN` roles, for SET paths
but does not classify superusers as application-facing or independently
approve the schema owner's identity. The generic scan also exempts
superusers; stop if any unlisted superuser is application-facing. Its direct
login check permits only the exact `postgres` login. Verify that this role is
used only by the reviewed migration/provider path and is absent from all
application runtime connection configuration; the migration cannot inspect
application secrets or external connection pools.

The application runtime gets `USAGE`, not `CREATE`, on `public` from the
existing runtime-grants migration. 0046 requires effective `USAGE` on `public`
for the data owner and never grants it. Removing schema `CREATE` from these
application-facing roles should not affect schema resolution or ordinary
table/API access. A PUBLIC-wide revocation is broader: check for other roles
or maintenance workflows that depend on it before making that separate change.

The verification remains **PENDING** until the authorized production
read-only checks and postflight are recorded. No production query or migration
is authorized by this runbook.
