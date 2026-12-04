# B2 activation and migration plan

New music uploads and embedded track artwork use B2 for all accounts once the
explicit credentials are configured and the database policy is enabled. The
legacy account allowlist and separate artwork switch are ignored. Migration
0037 defaults `vervfy_b2.policy.enabled` to false; keep this global database
gate disabled during migrations and validation. The deployment sets
`VERVFY_B2_ENABLED=1`, while `VERVFY_B2_ENABLED=0` remains the global emergency
off switch. Invalid settings leave the adapter unavailable and preserve
existing Supabase-backed playback. See [the global-default rollout](b2-global-default-rollout.md)
for production prerequisites and activation steps.

The B2 transport accepts only `VERVFY_B2_KEY_ID` and
`VERVFY_B2_APPLICATION_KEY`; it does not use the AWS credential chain, instance
metadata, or ambient profiles. `VERVFY_B2_PLAYBACK_SIGNING_KEY_B64` must be an
unpadded URL-safe base64 encoding of exactly 32 random bytes. Secrets are read
only at startup, are never logged, and are not committed to Render config.

## Schema changes

`0036_b2_disabled` creates the isolated B2 policy, object and egress ledgers. Its
trigger checks retained B2 and Supabase bytes under the existing global quota lock.
`0037_b2_track_runtime_api` adds `vervfy_b2.track_objects`, an append-only mapping
from an existing account-owned track to one ready B2 object. It does not add or
rewrite columns on the existing Supabase track table. The production object key
namespace is `media/<uuid>`. Disposable validation uses `validation/` outside this
adapter namespace.

The account application role has `USAGE` on `vervfy_b2` and execute permission on
seven narrowly scoped functions. It has no direct table access. The functions
derive the account from `app.current_user_id`, reject requests while the policy is
disabled, check track and object ownership, and expose only a boolean result for
each inventory entry. The migration preserves the existing 0034 production target
and deployment preflight. It is not applied on startup.

## Review and deployment sequence

1. Review the migration and ACL inventory changes in CI. Run the full upgrade in a
   disposable PostgreSQL cluster and confirm existing-account snapshots are equal.
2. Before any non-production deployment, back up that environment and review the
   forward-only 0036/0037 migration plan with its database owner. Do not run the
   existing production runner beyond its configured 0034 target.
3. Deploy to an isolated staging database first. Verify the migration head, default
   disabled policy, no direct B2 table privileges for `app_runtime`, exact function
   grants, combined quota concurrency and retained-row triggers.
4. Keep policy disabled and `VERVFY_B2_ENABLED=0` until a separate activation
   review. Startup must leave `app.state.b2_storage_adapter` empty. The isolated upload endpoint accepts only
   byte-identical copies for an existing account-owned track, while leaving its
   Supabase reference intact. The database reserves combined quota and the B2
   ledger appends the immutable track mapping. Normal uploads and playback remain
   Supabase unless the explicit startup gates and database policy are separately
   enabled after review.
5. Define a controlled migration from disposable `validation/` objects to no
   production objects. Do not reuse or relabel validation data as user media.
6. Before any rollout, complete isolated live provider checks with a restricted,
   expiring key. Then run application browser/session checks against synthetic
   accounts. Keep physical deletion unavailable throughout.

The current repo CI verifies SQL migration behavior in a fresh local PostgreSQL
cluster. No hosted database is targeted by these steps.
