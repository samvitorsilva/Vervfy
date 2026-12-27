# Supabase Storage cleanup identity

This setup uses the existing `vervfy-api` process and a dedicated Supabase Auth
user. It does not require a new Render service or the project's JWT signing
secret.

## Required order

1. Apply Alembic `0057_b2_account_deletion_outbox`.
2. Apply the tracked Supabase migration
   `20261227190147_storage_cleanup_api_permissions` through an execution path
   running as `supabase_admin`. The ordinary `postgres` login cannot assume
   `supabase_storage_admin`, which owns `storage.objects`; this migration
   deliberately refuses to run under the wrong role.
3. Apply Alembic `0058_storage_cleanup_api_permissions`.
4. In Supabase Dashboard, open **Authentication → Hooks → Custom Access Token**.
   Select the Postgres function
   `public.vervfy_storage_cleanup_access_token_hook` and save the hook.
5. Create a dedicated, confirmed Supabase Auth user for the cleanup process.
   Do not create a matching row in `public.users`; it is an infrastructure
   identity, not an application account.
6. Register that Auth user's UUID using the direct production migration login:
   `SELECT vervfy_storage.set_cleanup_principal('<AUTH_USER_UUID>', true);`
   The function accepts calls only when `session_user` is
   `vervfy_prod_migrator`.
7. Set these secrets on the existing `vervfy-api` service:
   - `VERVFY_STORAGE_CLEANUP_AUTH_EMAIL`
   - `VERVFY_STORAGE_CLEANUP_AUTH_PASSWORD`
   - `VERVFY_STORAGE_CLEANUP_AUTH_USER_ID`
   - `VERVFY_STORAGE_CLEANUP_PROJECT_API_KEY` (or use the existing
     `SUPABASE_PUBLISHABLE_KEY` / legacy `SUPABASE_ANON_KEY`)
8. Keep `VERVFY_PHYSICAL_STORAGE_CLEANUP=0` until a disposable-account
   end-to-end test confirms provider deletion and absence verification.

The Auth hook adds `user_role=storage_cleanup_worker` only for an enabled
UUID in `vervfy_storage.cleanup_principals`, and only for password sign-in or
token refresh. Disabling the row immediately makes the Storage RLS helper
reject the identity, even if an older access token has not expired.

## Emergency revocation

Run this through the direct `vervfy_prod_migrator` login:

```sql
SELECT vervfy_storage.set_cleanup_principal('<AUTH_USER_UUID>', false);
```

Then remove the Auth user and clear its credentials from Render. Do not enable
either physical deletion gate as part of identity provisioning.
