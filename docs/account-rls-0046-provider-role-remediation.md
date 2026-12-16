# 0046 provider-role blocker: read-only findings and remediation gate

**Decision: do not change provider memberships or retry 0046 until Supabase
confirms a supported configuration.** The current provider grants create
effective private-schema access for roles used by Supabase services. Revoking
or disabling those grants may satisfy 0046, but the available Supabase
documentation does not establish that doing so is supported or operationally
safe.

No production SQL was run for this investigation. The catalog facts below are
from the earlier read-only inspection; `vervfy_rls` was absent after the failed
0046 transaction, so effective privileges on that schema must be verified
after it exists (or inferred from membership and PostgreSQL's predefined-role
semantics).

## Observed memberships

The production catalog showed these relevant edges:

| Member role | Granted role | Grantor | ADMIN | INHERIT | SET | Meaning |
|---|---|---|---:|---:|---:|---|
| `supabase_etl_admin` | `pg_read_all_data` | `supabase_admin` | false | true | true | Can inherit or assume the read-all role |
| `supabase_read_only_user` | `pg_read_all_data` | `supabase_admin` | false | true | true | Can inherit or assume the read-all role |
| `postgres` | `pg_read_all_data` | `supabase_admin` | true | true | true | Provider/migration path; 0046 has a narrow `postgres` exception |
| `supabase_etl_admin` | `pg_monitor` | `supabase_admin` | false | true | true | Separate monitoring capability |
| `supabase_etl_admin` | `supabase_privileged_role` | `supabase_admin` | false | true | true | Separate provider capability |
| `supabase_read_only_user` | `pg_monitor` | `supabase_admin` | false | true | true | Separate monitoring capability |

`supabase_etl_admin` and `supabase_read_only_user` were login, non-superuser
roles with `INHERIT` enabled. `supabase_admin` was the provider's login
superuser and the grantor of the listed memberships. Do not change
`supabase_admin`, its administrator status, or the approved `postgres` path as
part of this remediation. No direct `supabase_admin` membership in
`pg_read_all_data` appeared in the inspected rows; its superuser status already
gives it unrestricted access. The query below enumerates all direct edges
touching `supabase_admin` as well, so do not treat that observation as a claim
that it has no other memberships.

`pg_read_all_data` is not a schema ACL that can be removed from just
`vervfy_rls`: PostgreSQL documents it as granting read access to all tables,
views, and sequences plus `USAGE` on all schemas, even without explicit ACLs.
Consequently, 0046 sees the provider roles as private-schema access holders
through their `INHERIT`/`SET` membership paths. It is correct for the current
strict policy to reject those paths. The expected private-schema ACLs alone
cannot override this predefined-role capability.

## Proposed after-state and impact

If, and only if, Supabase confirms that these edges are optional and that the
change is supported, the narrowest membership-edge change to remove both
access paths while preserving the other listed memberships would be:

| Member role | Edge before | Candidate edge after | Expected effect |
|---|---|---|---|
| `supabase_etl_admin` | `pg_read_all_data` (`ADMIN=false, INHERIT=true, SET=true`) | Same membership with `ADMIN=false, INHERIT=false, SET=false` | Removes inherited and assumable read-all privileges; leaves `pg_monitor` and `supabase_privileged_role` edges unchanged |
| `supabase_read_only_user` | `pg_read_all_data` (`ADMIN=false, INHERIT=true, SET=true`) | Same membership with `ADMIN=false, INHERIT=false, SET=false` | Removes inherited and assumable read-all privileges; leaves `pg_monitor` unchanged |
| `postgres` | `pg_read_all_data` (`ADMIN=true, INHERIT=true, SET=true`) | No change | Preserves provider administration and the exact 0046 exception |
| `supabase_admin` | Provider superuser/grantor | No change | Preserves provider administration |

This is a candidate target, **not an approved or safe-to-run change**. Supabase
documents `supabase_etl_admin` as the role used by Supabase Pipelines for
replication, with read-all access and RLS bypass. Removing its effective
`pg_read_all_data` capability is likely to break pipeline reads or initial
sync. The current public role documentation does not describe
`supabase_read_only_user` or certify that its membership can be changed; its
impact is unknown. A blanket `NOINHERIT` change on either login is not a
substitute: it affects other memberships and does not necessarily remove
`SET ROLE` access. Revoking these edges or changing their options without
provider approval risks service disruption and provider reconciliation.

No documented provider-supported privilege change is currently established
that both satisfies 0046 and preserves these services. If Supabase requires
these read-all paths, strict private-schema isolation and the current 0046
all-role check are incompatible for this project. Keep 0046 blocked rather than
exempting the roles or weakening the check.

## Read-only verification SQL

Run only in an explicitly approved read-only session. This script makes no
changes and works whether `vervfy_rls` exists or not; a missing schema is
reported as `NULL` for its schema privileges.

```sql
BEGIN TRANSACTION READ ONLY;

-- Role attributes, including whether the provider roles bypass RLS or can
-- replicate. Keep the output limited to the roles under review.
SELECT rolname, rolcanlogin, rolsuper, rolinherit, rolbypassrls,
       rolreplication, rolcreatedb, rolcreaterole
FROM pg_catalog.pg_roles
WHERE rolname = ANY (ARRAY[
    'supabase_admin',
    'supabase_etl_admin',
    'supabase_read_only_user',
    'pg_read_all_data',
    'postgres',
    'vervfy_prod_migrator',
    'app_runtime',
    'anon',
    'authenticated',
    'service_role',
    'vervfy_rls_data_owner'
])
ORDER BY rolname;

-- Direct membership edges touching the provider roles, builtin read role,
-- migration exception, or application-facing roles.
SELECT granted.rolname AS granted_role,
       member.rolname AS member_role,
       grantor.rolname AS grantor_role,
       m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid = m.member
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = m.grantor
WHERE granted.rolname = ANY (ARRAY[
          'supabase_admin', 'supabase_etl_admin',
          'supabase_read_only_user', 'pg_read_all_data',
          'postgres', 'vervfy_prod_migrator', 'app_runtime', 'anon', 'authenticated',
          'service_role', 'vervfy_rls_data_owner'
      ])
   OR member.rolname = ANY (ARRAY[
          'supabase_admin', 'supabase_etl_admin',
          'supabase_read_only_user', 'pg_read_all_data',
          'postgres', 'vervfy_prod_migrator', 'app_runtime', 'anon', 'authenticated',
          'service_role', 'vervfy_rls_data_owner'
      ])
ORDER BY granted.rolname, member.rolname, grantor.rolname;

-- Effective (including transitive) membership in the global read role.
-- Exposed roles must return false for both USAGE and SET.
SELECT r.rolname,
       pg_catalog.pg_has_role(r.oid, 'pg_read_all_data'::regrole, 'MEMBER')
           AS is_member,
       pg_catalog.pg_has_role(r.oid, 'pg_read_all_data'::regrole, 'USAGE')
           AS inherits_privileges,
       pg_catalog.pg_has_role(r.oid, 'pg_read_all_data'::regrole, 'SET')
           AS can_set_role
FROM pg_catalog.pg_roles AS r
WHERE r.rolname = ANY (ARRAY[
    'supabase_admin', 'supabase_etl_admin', 'supabase_read_only_user',
    'postgres', 'app_runtime', 'anon', 'authenticated', 'service_role'
])
ORDER BY r.rolname;

-- Every non-superuser with an effective or SET path to pg_read_all_data.
-- This catches indirect memberships, not just the provider's direct edges.
SELECT r.rolname,
       pg_catalog.pg_has_role(
           r.oid, 'pg_read_all_data'::regrole, 'USAGE'
       ) AS inherits_privileges,
       pg_catalog.pg_has_role(
           r.oid, 'pg_read_all_data'::regrole, 'SET'
       ) AS can_set_role
FROM pg_catalog.pg_roles AS r
WHERE NOT r.rolsuper
  AND r.oid <> 'pg_read_all_data'::regrole
  AND (
      pg_catalog.pg_has_role(r.oid, 'pg_read_all_data'::regrole, 'USAGE')
      OR pg_catalog.pg_has_role(r.oid, 'pg_read_all_data'::regrole, 'SET')
  )
ORDER BY r.rolname;

-- Effective private-schema rights. NULL means the schema does not yet exist.
WITH principals(role_name) AS (
    VALUES
        ('supabase_admin'), ('supabase_etl_admin'),
        ('supabase_read_only_user'), ('postgres'),
        ('app_runtime'), ('anon'), ('authenticated'), ('service_role'),
        ('vervfy_rls_data_owner')
)
SELECT p.role_name, n.oid IS NOT NULL AS schema_exists,
       CASE WHEN n.oid IS NULL THEN NULL ELSE
           pg_catalog.has_schema_privilege(p.role_name, n.oid, 'USAGE')
       END AS can_use,
       CASE WHEN n.oid IS NULL THEN NULL ELSE
           pg_catalog.has_schema_privilege(p.role_name, n.oid, 'CREATE')
       END AS can_create
FROM principals AS p
LEFT JOIN pg_catalog.pg_namespace AS n ON n.nspname = 'vervfy_rls'
ORDER BY p.role_name;

-- Direct ACLs (if the private schema exists); compare with the reviewed
-- expected non-owner entries: app_runtime USAGE and data-owner USAGE only.
SELECT pg_catalog.pg_get_userbyid(n.nspowner) AS schema_owner,
       grantee.rolname AS grantee,
       grantor.rolname AS grantor,
       acl.privilege_type, acl.is_grantable
FROM pg_catalog.pg_namespace AS n
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(n.nspacl, pg_catalog.acldefault('n'::"char", n.nspowner))
) AS acl
LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = acl.grantor
WHERE n.nspname = 'vervfy_rls'
  AND acl.grantee <> n.nspowner
ORDER BY grantee.rolname, acl.privilege_type;

-- All unexpected non-superuser paths checked by 0046. Run as the intended
-- migration login; if the schema is absent, this intentionally returns no
-- rows and is not by itself proof that the preflight will pass.
WITH private_schema AS (
    SELECT oid, nspowner
    FROM pg_catalog.pg_namespace
    WHERE nspname = 'vervfy_rls'
),
checked_roles AS (
    SELECT oid, rolname
    FROM pg_catalog.pg_roles
    WHERE NOT rolsuper
      AND oid NOT IN (
          current_user::regrole,
          'app_runtime'::regrole,
          'vervfy_rls_data_owner'::regrole
      )
      AND NOT (
          current_user::text = 'vervfy_prod_migrator'
          AND rolname = 'postgres'
      )
      AND rolname NOT IN ('pg_read_all_data', 'pg_write_all_data')
),
access_holders AS (
    SELECT r.oid, r.rolname
    FROM pg_catalog.pg_roles AS r
    CROSS JOIN private_schema AS s
    WHERE r.rolsuper
       OR r.oid = s.nspowner
       OR pg_catalog.has_schema_privilege(r.oid, s.oid, 'USAGE')
       OR pg_catalog.has_schema_privilege(r.oid, s.oid, 'CREATE')
)
SELECT checked.rolname AS unexpected_role,
       'effective schema USAGE' AS access_path,
       NULL::text AS access_holder
FROM checked_roles AS checked
CROSS JOIN private_schema AS s
WHERE pg_catalog.has_schema_privilege(checked.oid, s.oid, 'USAGE')
UNION ALL
SELECT checked.rolname, 'effective schema CREATE', NULL::text
FROM checked_roles AS checked
CROSS JOIN private_schema AS s
WHERE pg_catalog.has_schema_privilege(checked.oid, s.oid, 'CREATE')
UNION ALL
SELECT checked.rolname, 'SET ROLE to migration login', current_user::text
FROM checked_roles AS checked
WHERE pg_catalog.pg_has_role(
    checked.oid, current_user::regrole, 'SET'
)
UNION ALL
SELECT checked.rolname, 'SET ROLE to schema access holder', holder.rolname
FROM checked_roles AS checked
CROSS JOIN access_holders AS holder
WHERE checked.oid <> holder.oid
  AND pg_catalog.pg_has_role(checked.oid, holder.oid, 'SET')
ORDER BY unexpected_role, access_path, access_holder;

ROLLBACK;
```

Before approving any change, verify that none of `anon`, `authenticated`,
`service_role`, or `app_runtime` appears in the effective-membership or
private-schema-path results. The all-role query also identifies whether the
provider roles reach the schema through `pg_read_all_data` or another holder.

## Separately reviewed change and rollback plan

1. Keep migration 0046 unapplied. Ask Supabase Support to confirm in writing
   whether `supabase_etl_admin` and `supabase_read_only_user` memberships in
   `pg_read_all_data` are customer-modifiable, whether changing only their
   membership options is supported across provider upgrades, and which
   Supabase features would stop working.
2. Obtain a DBA review naming each exact membership edge, intended consumer,
   expected effect on pipelines/read-only operations, monitoring, maintenance
   window, and provider-approved rollback. Test the candidate on a disposable
   Supabase project with Pipelines and any relevant internal operations
   enabled. Do not use production for the rehearsal.
3. If and only if the provider and DBA approve the candidate, apply only the
   two membership-option changes shown above as a separate, controlled
   operation. Do not change `supabase_admin`, the `postgres` exception, the
   builtin role itself, or any unrelated memberships. Re-run the read-only
   verification and provider operation checks before retrying 0046.
4. Roll back by restoring the original `ADMIN=false, INHERIT=true, SET=true`
   options for both exact edges, then verify the grantor and all three options
   against the recorded before-state. If Supabase manages or recreates the
   memberships, use its supported recovery path rather than repeatedly
   overriding provider state.
5. If Supabase cannot confirm a supported change that preserves its services,
   stop. The safe outcome is a documented 0046 blocker, not an exception in
   the migration and not an unreviewed privilege change.

## References

- [Supabase Postgres roles](https://supabase.com/docs/guides/database/postgres/roles):
  describes `supabase_etl_admin` as used by Pipelines with read-all access and
  RLS bypass, and `supabase_admin` as an internal administrative role.
- [Supabase Cloud permissions](https://supabase.com/docs/guides/platform/permissions):
  documents provider service ownership assumptions for `auth` and `storage`.
- [PostgreSQL 17 predefined roles](https://www.postgresql.org/docs/17/predefined-roles.html):
  documents that `pg_read_all_data` grants read access and `USAGE` on all
  schemas, including without explicit ACLs.
