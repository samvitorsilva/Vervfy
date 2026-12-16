# 0046 provider-role membership options

**Project:** `llxmskxxchpmeavorusj`
**Scope:** read-only investigation of options for
`supabase_etl_admin` and `supabase_read_only_user`.
**Status:** blocked; no provider change is approved.

No SQL was changed or executed against production for this investigation.
Only read-only catalog transactions were used. No membership, role, default
ACL, schema, or migration state was changed. Migration 0046 remains unapplied.

## Executive conclusion

PostgreSQL permits changing membership options and revoking a membership. This
is a PostgreSQL feature, but the Supabase platform's support for changing these
provider-managed role edges is not established by the public documentation.
The approved-safe answer is therefore: **do not change either edge or role
until Supabase confirms the exact operation and persistence behavior**.

Changing only `INHERIT` and `SET` on the two edges would remove the
`pg_read_all_data` access paths seen by 0046. It would not remove
`pg_monitor`, `supabase_privileged_role`, role attributes, or direct database
ACLs. Revoking the membership is narrower in membership graph but broader in
effect: it removes all inherited and assumable `pg_read_all_data` privileges,
and should not be done if read-all access is a provider requirement.

No public Supabase document identifies a supported alternative
configuration for this project. The public docs establish the provider roles
and Pipelines behavior, but not a customer-approved narrow replacement for
`pg_read_all_data` or an approved way to modify these provider memberships.

## Before-state

The read-only catalog inspection found the following:

| Member | Granted role | Grantor | ADMIN | INHERIT | SET | Directly relevant role attributes |
|---|---|---|---:|---:|---:|---|
| `supabase_etl_admin` | `pg_read_all_data` | `supabase_admin` | false | true | true | LOGIN, NOBYPASSRLS false, replication true |
| `supabase_read_only_user` | `pg_read_all_data` | `supabase_admin` | false | true | true | LOGIN, NOBYPASSRLS false |
| `postgres` | `pg_read_all_data` | `supabase_admin` | true | true | true | No change; migration exception |
| `supabase_etl_admin` | `pg_monitor` | `supabase_admin` | false | true | true | Separate membership |
| `supabase_etl_admin` | `supabase_privileged_role` | `supabase_admin` | false | true | true | Separate membership |
| `supabase_read_only_user` | `pg_monitor` | `supabase_admin` | false | true | true | Separate membership |

`supabase_admin` is a login superuser and is the grantor of the provider
memberships. It is not enough to describe an edge as provider-managed; it must
remain an explicit stop condition for both the change and rollback. The exact
`postgres` membership also remains unchanged.

Effective read membership was confirmed:

| Role | Direct/indirect `pg_read_all_data` MEMBER | USAGE | SET |
|---|---:|---:|---:|
| `supabase_admin` | true | true | true |
| `supabase_etl_admin` | true | true | true |
| `supabase_read_only_user` | true | true | true |
| `postgres` | true | true | true |
| `app_runtime` | false | false | false |
| `anon` | false | false | false |
| `authenticated` | false | false | false |
| `service_role` | false | false | false |

This means the provider roles do not need a private-schema ACL: PostgreSQL's
`pg_read_all_data` gives read access to tables and `USAGE` on all schemas. It
is therefore a generalized read-all capability, not an isolated
`vervfy_rls` ACL.

## Effective table access

The catalog showed effective `SELECT` access, not direct role-specific table
ACL rows:

| Schema | `supabase_etl_admin` effective SELECT | `supabase_read_only_user` effective SELECT |
|---|---:|---:|
| `auth` | 27/27 relations | 27/27 relations |
| `public` | 20/20 relations | 20/20 relations |
| `storage` | 10/10 relations | 10/10 relations |

Neither role had effective INSERT, UPDATE, or DELETE on those sampled
application schemas. Direct table ACLs for the provider roles were not found;
read access was the effective result of role membership. Existing direct and
default ACLs for `PUBLIC`, exposed roles, provider-owned schemas, and
`postgres` remain separate findings and must not be confused with this
membership blocker.

## Provider ownership and dependencies

`supabase_admin` owns the provider schemas `auth`, `graphql`,
`graphql_public`, `storage`, `realtime`, and `vault`, while service-specific
objects are also owned by service roles such as `supabase_auth_admin` and
`supabase_storage_admin`.

Examples of provider ownership:

- `auth`: schema owner `supabase_admin`; application relations owned by
  `supabase_auth_admin`.
- `storage`: schema owner `supabase_admin`; relations and functions owned by
  `supabase_storage_admin`.
- `realtime`: schema and some objects owned by `supabase_admin`;
  realtime objects also owned by `supabase_realtime_admin`.
- `vervfy_prod_migrator` owns public application relations.

No object ownership by `supabase_etl_admin` or `supabase_read_only_user` was
found outside provider/global catalog dependencies. Their membership edges
therefore appear as capabilities rather than a path to owned application
objects. The `supabase_etl_admin` role had a database dependency
(`pg_shdepend`, type `a`) for `postgres`, and direct database `CREATE`,
`TEMP`, and `CONNECT`; those separate privileges must remain untouched.

There are no direct provider-owned default ACLs for
`pg_read_all_data`, `supabase_etl_admin`, or
`supabase_read_only_user`. The provider default ACL findings for
`supabase_admin` and `postgres` are separate.

## Candidate 1: change membership options

PostgreSQL supports updating an existing membership with:

```sql
GRANT pg_read_all_data TO member
WITH ADMIN false, INHERIT false, SET false;
```

This SQL is shown only for the before/after analysis. It was not executed.

The candidate before/after state is:

| Member | Before | After |
|---|---|---|
| `supabase_etl_admin` | `ADMIN=false, INHERIT=true, SET=true` | `ADMIN=false, INHERIT=false, SET=false` |
| `supabase_read_only_user` | `ADMIN=false, INHERIT=true, SET=true` | `ADMIN=false, INHERIT=false, SET=false` |
| `postgres` | `ADMIN=true, INHERIT=true, SET=true` | unchanged |
| `supabase_admin` | superuser and grantor | unchanged |
| `pg_monitor` | separate membership | unchanged |
| `supabase_privileged_role` | separate membership | unchanged |

Changing both options would produce the desired PostgreSQL mechanics:

- `INHERIT=false` removes automatic use of the read-all privileges.
- `SET=false` removes the ability to assume `pg_read_all_data`.
- `ADMIN=false` remains false, so these roles cannot administer the membership.
- Their own role attributes and separate memberships remain in place.
- `pg_read_all_data` itself remains unchanged.

Operational impact:

- `supabase_etl_admin` may lose the read-all capability used for initial sync,
  ongoing pipeline reads, or provider automation.
- Supabase Pipelines can require read access to selected tables and may fail
  source validation, initial sync, ongoing reads, or future table discovery.
- `supabase_read_only_user` may lose read access used by provider-managed
  read-only operations, dashboards, or internal automation. The public docs
  do not establish its exact purpose or a supported replacement.
- Provider upgrades or reconciliations may restore or reject the custom
  option values. Persistence is unknown.
- The change is not a provider-documented or Supabase-approved supported
  configuration.

Result for 0046: if the private schema exists and no alternate path reaches it,
the provider roles should no longer be treated as access holders through
these edges. 0046 would still reject other transitive paths, direct ACLs,
and any role that can `SET ROLE` to an access holder.

## Candidate 2: revoke the memberships

PostgreSQL permits:

```sql
REVOKE pg_read_all_data FROM member;
```

It was not executed. The before/after implications are:

| Member | Before | After |
|---|---|---|
| `supabase_etl_admin` | member of `pg_read_all_data` | not a member |
| `supabase_read_only_user` | member of `pg_read_all_data` | not a member |
| `pg_monitor` | unchanged membership | unchanged |
| `supabase_privileged_role` | unchanged membership | unchanged |
| `postgres` | membership unchanged | membership unchanged |

Revocation removes inherited and assumable access to the predefined role.
It does not alter `pg_read_all_data`, and it does not revoke direct object
ACLs or role attributes. It is more disruptive than changing options because
it removes both capabilities completely rather than merely disabling
inheritance and SET behavior.

This is not proven safe or supported for Supabase. In particular, it may break
Pipelines and provider read-only operations immediately or during provider
maintenance. It should not be selected until Supabase identifies a supported
narrow replacement and approves an exact grant/role model.

## Alternative supported configuration

No alternative supported configuration can be established from PostgreSQL
catalog evidence or the public Supabase docs. Possibilities are not
approvals:

- Replacing `pg_read_all_data` with explicit ACLs on selected public or
  application objects.
- Creating a narrower provider role for read access to selected schemas.
- Leaving provider read access in place and asking 0046 to separate
  provider roles from exposed application roles.
- Changing the private schema or migration to use a provider-owned role model.

None of these may be used as a workaround. Excluding or exempting
`supabase_etl_admin`, `supabase_read_only_user`, or `pg_read_all_data` from
0046 would weaken strict private-schema isolation and is not a resolution.

The public docs confirm Pipelines uses `supabase_etl_admin` for replication
and that it has read-all access, but they do not explicitly support changing
provider role memberships or promise that a narrow replacement is possible.
Therefore the only supportable conclusion is to request Supabase-approved
remediation rather than assume provider internals are disposable.

## Read-only verification

Run this only in an approved read-only transaction, as
`vervfy_prod_migrator` or another explicitly approved catalog-audit identity:

```sql
BEGIN TRANSACTION READ ONLY;

SELECT granted.rolname AS granted_role,
       member.rolname AS member_role,
       grantor.rolname AS grantor_role,
       m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members AS m
JOIN pg_catalog.pg_roles AS granted ON granted.oid=m.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid=m.member
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=m.grantor
WHERE granted.rolname='pg_read_all_data'
  AND member.rolname IN (
      'supabase_etl_admin','supabase_read_only_user','postgres'
  )
ORDER BY member.rolname;

SELECT r.rolname,
       pg_catalog.pg_has_role(r.oid,'pg_read_all_data'::regrole,'MEMBER') AS member,
       pg_catalog.pg_has_role(r.oid,'pg_read_all_data'::regrole,'USAGE') AS inherits,
       pg_catalog.pg_has_role(r.oid,'pg_read_all_data'::regrole,'SET') AS can_set
FROM pg_catalog.pg_roles AS r
WHERE r.rolname IN (
    'supabase_etl_admin','supabase_read_only_user',
    'postgres','app_runtime','anon','authenticated','service_role'
)
ORDER BY r.rolname;

SELECT n.nspname, r.rolname,
       pg_catalog.has_schema_privilege(r.oid,n.oid,'USAGE') AS can_use,
       pg_catalog.has_schema_privilege(r.oid,n.oid,'CREATE') AS can_create
FROM pg_catalog.pg_namespace AS n
CROSS JOIN pg_catalog.pg_roles AS r
WHERE n.nspname='vervfy_rls'
  AND r.rolname IN (
      'supabase_etl_admin','supabase_read_only_user',
      'postgres','app_runtime','vervfy_rls_data_owner',
      'anon','authenticated','service_role'
  )
ORDER BY r.rolname;

SELECT grantee.rolname, grantor.rolname, acl.privilege_type,
       acl.is_grantable
FROM pg_catalog.pg_namespace AS n
CROSS JOIN LATERAL pg_catalog.aclexplode(
    COALESCE(n.nspacl,pg_catalog.acldefault('n'::"char",n.nspowner))
) AS acl
JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee
JOIN pg_catalog.pg_roles AS grantor ON grantor.oid=acl.grantor
WHERE n.nspname='vervfy_rls';

ROLLBACK;
```

## Rollback plan

The rollback must restore only the exact provider edges and must not recreate
or weaken private-schema isolation.

1. Record a separate, reviewed before-state snapshot containing the exact
   grantor, `ADMIN`, `INHERIT`, `SET`, provider role attributes, and effective
   schema/table privileges.
2. If option changes were approved and later removed, restore both provider
   membership rows to:
   - grantor `supabase_admin`
   - `ADMIN=false`
   - `INHERIT=true`
   - `SET=true`
3. Restore each edge independently; do not grant `pg_read_all_data` to another
   role, change `supabase_admin`, or change the `postgres` membership.
4. Use the Supabase-supported provider repair mechanism if provider automation
   owns or reconciles these memberships. Do not repeatedly override provider
   state.
5. Re-run the read-only verification and provider operations checks:
   - effective USAGE/SET for both provider roles,
   - private-schema ACL and effective access,
   - Pipelines source validation, initial sync, and ongoing replication,
   - read-only/internal provider operations identified by Supabase.
6. Stop 0046 if any provider or application role reaches `vervfy_rls` through
   direct ACL, inheritance, or SET membership. The rollback must not remove
   the private-schema check or add a role exception.

If a full membership is revoked rather than option-changed, rollback restores
the exact same membership and options under the provider-approved grantor.
The restored state is the blocker state, so it is an operational rollback,
not evidence that 0046 is safe to retry.

## Decision

Migration 0046 can preserve the existing memberships only with a narrow,
fail-closed implementation:

- The exact `supabase_etl_admin` and `supabase_read_only_user` membership
  edges must remain `ADMIN=false, INHERIT=true, SET=true`, with grantor
  `supabase_admin`.
- No arbitrary role may be allowed as an equivalent provider role.
- Application-facing roles are independently checked so they cannot inherit
  or assume `pg_read_all_data`, either provider role, or another access holder.
- The private schema must still have exact owner, app-runtime, and data-owner
  ACLs, with no PUBLIC or provider direct ACL.
- The private schema must contain no tables and only the exact approved
  SECURITY DEFINER functions.

Residual risk remains:

- `pg_read_all_data` inherently grants read-all table privileges and schema
  USAGE. The provider roles retain that capability outside this migration.
  The strict guarantee is therefore limited to no direct private-schema ACL,
  no private-schema table, no provider function EXECUTE grant, and no
  application-facing role reaching the provider membership.
- Future private-schema objects or grants could increase provider reach even
  without changing 0046. The exact postflight ACL/function checks are needed
  after migration and a separate security review is needed before future
  private-schema changes.
- Supabase provider role reconciliation remains outside repository control.
  The migration fails closed if the exact provider edge changes.

## References

- [PostgreSQL 17 role membership](https://www.postgresql.org/docs/17/role-membership.html)
- [PostgreSQL 17 GRANT](https://www.postgresql.org/docs/17/sql-grant.html)
- [PostgreSQL 17 predefined roles](https://www.postgresql.org/docs/17/predefined-roles.html)
- [Supabase Postgres roles](https://supabase.com/docs/guides/database/postgres/roles)
- [Supabase Pipelines setup](https://supabase.com/docs/guides/database/replication/pipelines)
- [Supabase Cloud permissions](https://supabase.com/docs/guides/platform/permissions)
