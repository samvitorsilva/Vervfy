# B2 account-scoped canary

B2 uploads and online playback require `VERVFY_B2_ENABLED=1`, exactly one valid
account ID in `VERVFY_B2_ACCOUNT_ALLOWLIST`, valid startup credentials, and an
enabled B2 database policy. Defaults are disabled and empty. The allowlist
applies to the B2 upload and playback HTTP
routes and to B2 selection in the existing track playback lease. Other accounts
continue using their existing Supabase lease. B2 offline-purpose leases are
rejected. Browser offline downloads remain the existing local feature and do not
use B2.

## Prepare activation

1. Verify the account ID, private B2 bucket credentials, enabled B2 database
   policy, retained-byte and egress quota policy, and runtime database grants in
   the intended environment. Keep the existing Supabase configuration intact.
2. Deploy the reviewed application build with B2 disabled, the account
   allowlist empty, and credentials unset. Confirm ordinary Supabase playback
   still works.
3. Set these service environment variables only after the account and quota
   checks pass and the database policy has been separately enabled:

   ```sh
   VERVFY_B2_ENABLED=1
   VERVFY_B2_ACCOUNT_ALLOWLIST=<exact-account-id>
   VERVFY_B2_KEY_ID=<bucket-scoped-key-id>
   VERVFY_B2_APPLICATION_KEY=<bucket-scoped-application-key>
   VERVFY_B2_PLAYBACK_SIGNING_KEY_B64=<url-safe-base64-of-32-random-bytes>
   ```

   Store all secret values in the service secret manager; do not place them in
   shell history or this file. Startup refuses multi-account lists, malformed
   secrets, and missing credentials. The B2 SDK uses only these explicit
   credentials and the fixed B2 endpoint; it does not use ambient AWS credentials.
   Restart/redeploy through the normal release process to load settings. The
   current Render config keeps `VERVFY_B2_ENABLED=0` and contains no B2 secrets.
   This application change does not enable the database policy.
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
