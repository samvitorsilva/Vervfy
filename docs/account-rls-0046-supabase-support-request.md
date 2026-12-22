# Supabase Support Request: 0046 private-schema access blocker

**Subject:** Supported remediation for provider-role access blocking account RLS migration

**Project reference:** supplied only through the private support portal

Hello Supabase Support,

We are preparing the production account-RLS migration `0046_account_rls_remediation`.
Its postflight check requires strict isolation of the `vervfy_rls` private
schema: application-exposed roles and other unapproved roles must not inherit
or `SET ROLE` into schema access.

In a fresh private catalog audit, verify whether
`supabase_etl_admin` or `supabase_read_only_user` are members of PostgreSQL's
`pg_read_all_data` role and whether their membership options grant inherited
or assumable access. Share project-specific findings only through the private
support channel. Because `pg_read_all_data` grants read access and `USAGE` on
all schemas, such paths can make provider roles private-schema access holders.

The narrow proposed change, if supported, would be to set `INHERIT=false` and
`SET=false` on only the affected membership edges, leaving other role
memberships and provider administrator roles unchanged. **No change is
authorized by this request template.** We are
concerned it could affect Supabase-managed operations: Supabase documents
`supabase_etl_admin` as used by Pipelines and as having read-all access; the
impact on `supabase_read_only_user` is unclear.

Could you please confirm:

1. Is changing these two membership options officially supported for a
   Supabase-hosted project? Is it expected to persist through provider
   maintenance and upgrades?
2. Would this change disrupt Supabase Pipelines, read-only functionality, or
   any other internal provider operations?
3. Is there an alternative supported configuration that prevents these roles
   from accessing the application's private schema while preserving their
   required provider capabilities?
4. Can Supabase provide or approve a specific remediation that preserves
   provider functionality and allows the migration's strict isolation check
   to pass?

We will not change provider grants or retry the migration until we receive
guidance. Please include any required testing, rollout, and rollback steps in
your recommendation.

Thank you.
