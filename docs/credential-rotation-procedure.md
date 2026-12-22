# Render / Supabase database credential rotation

Prepared 2026-12-05. This is a value-free cutover guide; no credential or
service configuration has been changed for rotation. The user has deferred
precautionary rotation. Keep physical deletion disabled and do not run migrations
as part of rotation.

## Current observed state

- The connected Render workspace lists one Vervfy web service. Its environment
  includes the key names `DATABASE_URL` and
  `GOOGLE_IDENTITY_LOOKUP_DATABASE_URL`. Secret values and inherited environment
  group variables are not available to this review.
- The connected Supabase project reports `ACTIVE_HEALTHY`. Its database password
  was not read or changed.
- Render deployed commit `581f910`; automatic deploys are off. The new database
  credential is not configured.
- Exposure remains unconfirmed: source/history and local logs contained only
  test/example values, while the Render log search failed and could not inspect
  historical production logs. The user chose to defer precautionary rotation.
  No database password was changed.

## Coordinated cutover

1. In Render, inspect linked environment groups and every database consumer
   (service, CI, operator tools, and any workers outside this workspace). In the
   Dashboard, check whether `GOOGLE_IDENTITY_LOOKUP_DATABASE_URL` points to the
   same project and login role as `DATABASE_URL`. Update it only if it uses the
   credential being rotated; do not infer this from its name.
2. Inspect the connection-string usernames privately in the Render Dashboard
   and confirm the app login role and grants with the database owner. Never
   share connection strings or rotate an administrator/shared role as though
   it were app-only. If role ownership or pooler behavior is unclear, stop and
   have the database owner review the scope before changing the password.
3. Generate the replacement in the approved password manager. Keep it out of
   chat, shell history, command arguments, checked-in files, and logs. Preserve
   the existing host, username, database, port/pooler mode, TLS options, and
   other connection parameters. URL-encode the password exactly once when
   building the connection URL.
4. Rotate only the confirmed login role. For the project's main `postgres`
   database password, use the selected project's [Database Settings](https://supabase.com/dashboard/project/_/database/settings)
   page. If the app uses a custom login role, use a trusted database client and
   its hidden password prompt (for example, `psql`'s `\password` command) to
   change that role; do not put a literal password in SQL. This changes a
   credential, not the schema. Do not rotate the Supabase API signing secret or
   Storage API key as part of this database password change.
5. In the Render Dashboard, update `DATABASE_URL` and any confirmed matching
   secondary variable at their source of truth (service or environment group).
   Choose **Save only** so the value is stored without deploying. Do not paste
   the value into chat or ask the agent to echo it. Verify the variable names
   and new value privately in the Dashboard.
6. After both Supabase and Render show the replacement is configured, tell the
   reviewer that rotation is confirmed. Do not send the secret itself. A
   same-role change may interrupt new connections before the staged Render
   configuration is active, so schedule a maintenance window and be ready to
   activate the saved Render configuration promptly.
7. When rotation is later resumed, deploy the reviewed configuration and verify
   fresh database connections, readiness, login, upload, playback/range, artwork,
   offline playback, and two-account isolation. Check sanitized errors and logs.
   If a check fails, stop and use the rollback plan below; do not run migrations
   or enable physical deletion.

## Cutover choices

- **Same role/password replacement:** simplest, but allow for interruption.
  Existing pooled sessions can survive the password change, so a healthy old
  connection does not prove rotation. Deploy/restart to recycle pools and verify
  new connections.
- **Overlapping runtime identities:** can reduce interruption, but only after
  reviewing role membership, object ownership, role-specific policies and
  pooler support. Provision an equivalent least-privilege login, verify it,
  switch all consumers and recycle pools, then revoke the old login after the
  observation window. Do not copy administrator privileges or use a migration
  as a shortcut.

Render **Save only** stores the new value without activating it. Ensure all
instances and external consumers use the new version before retiring an old
overlapping login.

## Other secrets are separate rotations

- Supabase database passwords do not rotate Storage API keys. For modern secret
  API keys, add a replacement, verify the application's actual headers/client
  support, update backend consumers, restart, verify Storage signing/read/write,
  and then revoke the old key. Never expose it through `NEXT_PUBLIC` variables.
- Legacy `service_role` JWT keys require a separate migration/rotation plan; do
  not rotate the project's JWT signing secret just to change a database
  password. That can affect other consumers and tokens.
- Render API tokens and `VERVFY_SECRET_KEY` are separate credentials. Do not
  rotate them implicitly; session-key changes can invalidate sessions and OAuth
  state.

## Acceptance and rollback

Verify fresh authenticated DB connections with no secret output, readiness,
login/logout, OAuth round trip, upload status, playback/range/lease renewal,
artwork, offline playback, and two-account isolation. Inspect sanitized errors
and confirm no elevated runtime grants. Observe all workers and pools.

Before revocation, an overlap rollout can return to the old secret version and
restart affected consumers. After revocation, rollback requires an explicitly
approved new credential or reactivation; restoring only an old Render value
will fail. If the old credential is compromised, do not restore it. Stop on
failed verification; leave deletion disabled.

## References

- [Render environment variables and save behavior](https://render.com/docs/configure-environment-variables)
- [Supabase database roles and passwords](https://supabase.com/docs/guides/database/postgres/roles)
- [Supabase API key types and rotation](https://supabase.com/docs/guides/getting-started/api-keys)

The current Supabase changelog was reviewed; no relevant breaking change alters
these steps. Live secret values were not read or changed.
