# Supabase Storage cleanup identity

This setup uses the existing `vervfy-api` process and a dedicated Supabase Auth
user. It does not require a new Render service or the project's JWT signing
secret.

## Required order

1. Apply Alembic `0057_b2_account_deletion_outbox`.
2. Apply the tracked Supabase migration
   `20261227190147_storage_cleanup_api_permissions` with the Supabase CLI
   migration workflow (`supabase db push`) using the project database
   connection as `postgres`. Check the pending migration list first so this
   applies only reviewed migrations. The CLI records the version in
   `supabase_migrations.schema_migrations`, which the Alembic runner verifies.
   The migration uses Supabase's supported policy-grant mechanism to create
   policies on `storage.objects` without assuming or changing the managed
   `supabase_storage_admin` role.
3. Run `scripts/preflight_0058_storage_cleanup.sql` as `postgres`.
   It requires exact Alembic 0057, confirms both physical deletion gates are
   closed, and temporarily grants CREATE on `public` and `vervfy_storage`.
   It verifies the persistent 0046 SET ROLE membership without changing it.
4. Apply Alembic `0058_storage_cleanup_api_permissions` using the direct
   `vervfy_prod_migrator` login. Its preflight verifies those DBA grants.
5. After the production migration runner succeeds, run
   `scripts/postflight_0058_storage_cleanup.sql` as `postgres`.
   It revokes both temporary CREATE grants and verifies they are absent,
   while preserving the persistent 0046 SET ROLE membership.
6. In Supabase Dashboard, open **Authentication → Hooks → Custom Access Token**.
   Select the Postgres function
   `public.vervfy_storage_cleanup_access_token_hook` and save the hook.
7. Create a dedicated, confirmed Supabase Auth user for the cleanup process.
   Do not create a matching row in `public.users`; it is an infrastructure
   identity, not an application account.
8. Register that Auth user's UUID using the direct production migration login:
   `SELECT vervfy_storage.set_cleanup_principal('<AUTH_USER_UUID>', true);`
   The function accepts calls only when `session_user` is
   `vervfy_prod_migrator`.
9. Set these secrets on the existing `vervfy-api` service:
   - `VERVFY_STORAGE_CLEANUP_AUTH_EMAIL`
   - `VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD`
   - `VERVFY_STORAGE_CLEANUP_AUTH_USER_ID`
   - `VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY` (or use the existing
     `SUPABASE_PUBLISHABLE_KEY` / legacy `SUPABASE_ANON_KEY`)
10. Render outbound database connections are IPv4-only. Supabase direct
    database endpoints are IPv6-only unless the project has the IPv4 add-on.
    Use the Supabase **shared Session pooler** connection (port 5432), not
    transaction mode. Set `VERVFY_STORAGE_CLEANUP_POOLER_HOST` to the exact
    pooler hostname shown in Supabase's Connect dialog, and configure
    `VERVFY_STORAGE_CLEANUP_DATABASE_URL` with the dedicated role username
    `storage_cleanup_worker.<PROJECT_REF>`, that exact host, port 5432,
    database `postgres`, and query options
    `sslmode=verify-full&sslrootcert=/etc/secrets/supabase-root.crt`.
    Keep the CA path identical to `VERVFY_STORAGE_CLEANUP_CA_FILE`.
    The application validates the exact configured pooler host and role;
    it does not accept an arbitrary `.pooler.supabase.com` host.
11. Keep `VERVFY_PHYSICAL_STORAGE_CLEANUP=0` until a disposable-account
    end-to-end test confirms provider deletion and absence verification.

The Auth hook adds `user_role=storage_cleanup_worker` only for an enabled
UUID in `vervfy_storage.cleanup_principals`, and only for password sign-in or
token refresh. Disabling the row immediately makes the Storage RLS helper
reject the identity, even if an older access token has not expired.

The Storage API connects to PostgreSQL as `supabase_storage_admin`, not
PostgREST's `authenticator` role. The helper verifies that Storage-specific
session identity before permitting the scoped delete operation.

## Emergency revocation

Run this through the direct `vervfy_prod_migrator` login:

```sql
SELECT vervfy_storage.set_cleanup_principal('<AUTH_USER_UUID>', false);
```

Then remove the Auth user and clear its credentials from Render. Do not enable
either physical deletion gate as part of identity provisioning.
