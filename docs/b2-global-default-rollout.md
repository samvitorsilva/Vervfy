# Backblaze B2 global default

New audio uploads and embedded track artwork use B2 for every account when the
application adapter is configured and the database policy is enabled. The old
`VERVFY_B2_ACCOUNT_ALLOWLIST` and `VERVFY_B2_ARTWORK_ENABLED` values do not
restrict eligibility. `VERVFY_B2_ENABLED=0` remains an operator-controlled
global off switch.

Existing Supabase object references are not migrated or rewritten. Playback
continues to dispatch from each track's existing provider mapping. B2 playback
still requires the authenticated account session and account-owned ledger
mapping; offline access remains controlled by `VERVFY_B2_OFFLINE_ENABLED`.

## Deployment prerequisites

Revision `0042_b2_transfer_budgets` contains the normal upload, artwork,
playback, and quota functions. `0043_read_track_artwork_holds` adds a read-only
lookup used by legacy recovery tooling; normal application uploads do not
call it. Global upload activation does not require 0043 or legacy recovery.

Before enabling B2 in production:

1. Apply the reviewed production database migrations through the current B2
   ledger and quota revisions. Confirm `vervfy_b2` objects, RLS policies,
   functions, and the narrow `app_runtime` grants match the reviewed migration
   state. Keep the existing storage-write pause and migration safeguards.
2. Supply `VERVFY_B2_KEY_ID`, `VERVFY_B2_APPLICATION_KEY`, and
   `VERVFY_B2_PLAYBACK_SIGNING_KEY_B64` through the Render secret store. The
   signing key must be unpadded URL-safe base64 encoding of 32 random bytes.
3. Confirm the configured private bucket and key scope match the B2 adapter's
   expected bucket, endpoint, and `media/` object prefix. Confirm B2 daily,
   monthly, per-account storage, and egress limits are set to the intended
   production values.
4. Keep the database's singleton B2 policy disabled while applying migrations
   and validating the provider configuration. Enable that policy only after
   the checks pass, then restart the app with `VERVFY_B2_ENABLED=1`.
5. Verify a newly created account without any allowlist entry can upload audio,
   play it through the authenticated B2 lease, and upload/read embedded artwork.
   Verify an existing Supabase-backed track still plays through Supabase.

Do not run a file migration as part of this activation. B2 object failures after
allocation remain held for reconciliation, quotas are not refunded, and this
change adds no physical deletion path.
