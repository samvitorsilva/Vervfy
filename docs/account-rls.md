# Account RLS trust boundary

Migration `0046_account_rls_remediation` scopes direct account-table access for
`app_runtime` with PostgreSQL row-level security. Tenant and session policies
read `app.current_user_id` and `app.current_session_id`.

Migration 0046 also accounts for the two provider-managed Supabase roles
`supabase_etl_admin` and `supabase_read_only_user`. It preserves their exact
existing `pg_read_all_data` memberships but validates that the membership
edges are granted by `supabase_admin` with `ADMIN=false`, `INHERIT=true`, and
`SET=true`. No membership or option is revoked or modified.

The private-schema check permits only those exact provider membership edges.
It independently rejects `app_runtime`, `anon`, `authenticated`, `service_role`,
and other application-facing roles if they inherit or can assume
`pg_read_all_data` or either provider role. Arbitrary roles cannot inherit or
assume private-schema access merely because a provider role is known.

Residual provider risk remains: `pg_read_all_data` itself grants schema
`USAGE` and read-all table privileges. The migration does not weaken or
redefine that predefined role. It relies on exact private-schema ACLs, exact
function ACLs, no private-schema tables, and the absence of application-facing
paths to the provider roles. Future private-schema objects or role memberships
require a separate security review.

The backend supplies those values through SQLAlchemy session metadata. The
`after_begin` listener in `db.py` binds the values as parameters to
`set_config(..., true)`, making them transaction-local. Each transaction
reapplies the context from its own session metadata; PostgreSQL clears the
values when that transaction ends. Tenant-scoped backend code creates a
separate session with the authenticated user ID, and session lookups provide
both the user and session IDs.

These settings are context, not database-authenticated identity. A principal
with the `app_runtime` database credentials can set either custom GUC itself.
RLS therefore protects ordinary backend query paths, but does not defend
against arbitrary SQL execution as `app_runtime` or a compromised backend
credential. Treat `app_runtime` as a trusted server-side principal; never
expose its credentials to clients.

## Artwork cache behavior

`artist_images_for_names` accepts batches of at most 500 names. The backend
splits larger sets into bounded calls, preserving behavior for large libraries.

The PostgreSQL backend writes `track_cover_cache` through its narrow
upsert function. Migration `0048_track_cover_cache_reader` adds a bounded
read function in the isolated `vervfy_cover_cache` schema that accepts at
most 500 cache keys and returns only the requested rows. It is owned by
`vervfy_rls_data_owner`, runs as a security-definer function with a fixed
search path, and is executable only by `app_runtime` among application-facing
roles. The runtime reads fresh results
before contacting TheAudioDB, and refreshes stale or missing entries through
the existing globally paced lookup path.
