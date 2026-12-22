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

## Run one direct-upload canary during the Supabase HTTP 402 outage

Use this procedure in place of the healthy-Supabase playback baseline above.
Record the live commit, successful application startup, database revision
0039_b2_artwork_mappings, and the private-bucket probe's specific HTTP 402.
Other bucket verification failures are stop conditions. Existing Supabase
tracks may remain unavailable throughout this check, including after rollback.

1. In the owner's signed-in session obtain the ID from /api/me. Match it
   against the single allowlist entry. Record the original app flag, allowlist
   and database policy state. Verify the B2 bucket is private, the key is
   bucket-scoped, the inventory reconciles and retained and egress quotas
   have headroom for upload verification, playback and seek. Preserve all
   limits, existing storage references and physical cleanup holds.
2. With the app flag off, configure the one account and secrets described
   above. Enable only the singleton database policy's enabled field, then
   enable the app flag and restart on the verified release. Check startup.
3. Upload one fresh synthetic WAV once using the normal library upload UI.
   Confirm the B2 routing log and owner-scoped ready object and track mapping.
   Play it and confirm time advances. Seek halfway and confirm playback resumes
   there with a successful B2 range response (206 and matching Content-Range).
   Record status, byte counts and ledger deltas without copying lease URLs.
4. Verify the configured allowlist still contains exactly that owner, the
   media request requires a signed-in session, and existing Supabase references
   are intact. B2 offline issuance stays disabled. Do not use another user's
   media or force a quota rejection in production.
5. On any failure or uncertain PUT, stop without retry. Disable the app flag,
   clear the allowlist, restore the database policy to disabled and restart.
   Verify policy and app readback and that new B2 issuance is closed. Preserve
   the synthetic object, ledger charges and mapping. A B2-only track may be
   unavailable after rollback. Record the Supabase outage separately.
