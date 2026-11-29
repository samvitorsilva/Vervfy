# B2 account-scoped canary

B2 uploads and online playback require both `VERVFY_B2_ENABLED=1` and an exact
account ID in `VERVFY_B2_ACCOUNT_ALLOWLIST` (comma-separated IDs). Defaults are
disabled and empty. The allowlist applies to the B2 upload and playback HTTP
routes and to B2 selection in the existing track playback lease. Other accounts
continue using their existing Supabase lease. B2 offline-purpose leases are
rejected. Browser offline downloads remain the existing local feature and do not
use B2.

## Prepare activation

1. Verify the account ID, private B2 bucket credentials, enabled B2 database
   policy, retained-byte and egress quota policy, and runtime database grants in
   the intended environment. Keep the existing Supabase configuration intact.
2. Deploy the reviewed application build while leaving the two B2 variables
   unset. Confirm ordinary Supabase playback still works.
3. Set these service environment variables only after the account and quota
   checks pass:

   ```sh
   VERVFY_B2_ENABLED=1
   VERVFY_B2_ACCOUNT_ALLOWLIST=<exact-account-id>
   ```

   Supply credentials through the service's secret manager; do not put them in
   shell history or this file. Restart/redeploy the service through the normal
   release process to load the settings. No database migration is part of this
   application activation.
4. With a synthetic or explicitly approved account track, verify B2 upload,
   playback and seeking, quota rejection, logout/session revocation, and a
   second account's continued Supabase playback. Confirm offline-purpose B2
   lease requests are denied.

## Rollback

Set `VERVFY_B2_ENABLED=0` and clear `VERVFY_B2_ACCOUNT_ALLOWLIST`, then restart
the service. This disables new B2 uploads and lease issuance and restores
Supabase playback where a Supabase reference exists. It does not delete B2
objects, refund retained-byte or egress charges, or invalidate already issued
short-lived leases. Keep the existing Supabase references and B2 quota ledger
intact; do not use deletion or quota changes as rollback.
