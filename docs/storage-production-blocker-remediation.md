# Production ACL and legacy-inventory preparation

These are separate, explicit plan/apply operations. This public runbook contains
no current production snapshot; obtain fresh evidence through the approved
read-only audit before planning. The procedures do not run migrations or call
provider write/delete endpoints by themselves.

## Required execution order

After an explicitly approved release of the pause-capable application, pause
and drain every storage writer and cleanup worker. Keep them paused through
these separately planned and approved stages: (1) ACL repair, (2) stale-audio
detachment, (3) legacy registration, (4) migration through 0034, (5) historical
size charges, and (6) byte reconciliation. Each stage requires a fresh plan
digest, explicit approval before its production write, and successful
postflight before proceeding. Stop on any mismatch or failure. This runbook
does not authorize a deployment or production write.

## ACL repair

The repair is limited to `public.auth_sessions`, `public.alembic_version`,
`public.artist_images`, and `public.track_cover_cache`. It requires the
restricted migration login, verified TLS/project/revision, a maintenance-window
confirmation, an independently approved plan digest, and an authorization
expiry within 15 minutes. It rejects unexpected owners, RLS state, privileges,
column ACLs, or role grants.

It preserves the intended `app_runtime` grants: `SELECT, INSERT, DELETE` on
`auth_sessions`; `SELECT, INSERT, UPDATE` on both cache tables; and no
`app_runtime` grant on `alembic_version`. It removes direct grants to
`anon`, `authenticated`, and `service_role` from those four internal tables,
and preserves the existing `postgres` grants on the two cache tables.
It does not enable or disable RLS, change tenant-table grants/policies, alter
rows, or change Supabase-wide default privileges.
Before approval, confirm no deployed component depends on Supabase
`anon`, `authenticated`, or `service_role` Data API access to these tables.
The latest read-only audit found the four target tables have no RLS, and those
roles currently have broad table privileges. Repository code accesses
`auth_sessions`, `artist_images`, and `track_cover_cache` through `app_runtime`;
the ACL repair preserves those intended grants. The service key is used by the
repository's Storage API adapter, not for these table queries.
Do not treat any previous production snapshot as current. Re-run the guarded
read-only audit and verify table ownership, RLS state, ACLs, application role
grants, and tenant data before preparing a plan. The repair only applies to the
specific tables and privileges confirmed by that fresh, reviewed plan.

Do not infer production connections, query history, external role usage, or
Data API exposure from this document. Obtain API/service-owner confirmation
before revoking grants; query history and idle connections cannot identify
every consumer.

The strict runner preflight and its signed read-only plan are required; an
ad hoc connection or snapshot does not verify the runner's TLS, project, role,
or authorization requirements.

Do not infer production inventory, cleanup claims, or service state from this
document. Before any apply, stop uploads, processing/artwork workers,
retries/schedulers, out-of-band object writers, and cleanup workers at their
control planes; wait for in-flight database transactions and Storage requests
to drain; then recheck for zero active claims and stable inventory. Keep them
paused through all approved changes. The repair does not alter grants or
policies on tenant-RLS tables or unrelated service-role-accessible tables.

After configuring the restricted migration URL and CA in the approved
environment, obtain external API-owner approval and pause/drain writers. Then
generate a fresh guarded read-only plan:
Use `docs/storage-production-runner.env.example` as the placeholder-only
template; keep any populated copy outside the repository with owner-only
permissions.

```sh
: "${VERVFY_PRODUCTION_PROJECT_REF:?set approved project ref}"
python scripts/storage_production_acl_repair.py plan \
  --plan-file /secure/path/internal-acl-plan.json \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF" \
  --confirm-maintenance-window
```

Review the private plan and its printed SHA-256. Only after independent
approval, run `apply` with the same arguments plus
`--approved-sha256 <approved-digest>` and
`--authorization-expires-at <UTC-expiry-within-15-minutes>`. The command runs
the normal strict production preflight after repair. If that check fails, stop;
do not continue to stale-reference detachment, registration, or migration.

## Legacy registration and size verification

At revision 0032 or 0033, the registration tool snapshots all non-null storage
references in `tracks.storage_path`, `tracks.cover_path`,
`artist_photos.storage_path`, and `upload_jobs.storage_path`, plus the complete
existing lifecycle ledger. It only plans missing non-`v2/` references.
Unregistered `v2/` paths, incompatible existing ledger rows, drift, unsafe
paths, or a count other than the approved count block the operation.

Each new row gets a stable UUIDv5 derived from the immutable namespace and
path, with `tenant_id=NULL`, `kind/classification='legacy'`, `state='hold'`,
and no reservation token. Use the private audit to identify existing ledger
rows and confirm their catalog matches; compatible rows are preserved. The
apply transaction locks reference tables and the ledger,
rechecks the plan snapshot, inserts only those rows, and creates no cleanup
jobs. Replaying the same plan is a no-op.

Use a fresh private audit to identify stale references, their approved path
hashes, and historical byte counts. Never place those identifiers or counts in
this public runbook. Before legacy registration, detach approved stale
references through the guarded stale-audio tool at revision 0032 or 0033. This
uses the `app_runtime` tenant-scoped update and normal lifecycle trigger to
create held legacy tombstones. It preserves track rows, playlists, and history,
and does not delete storage data. Tombstones remain uncharged until after
migration 0034.

Plan and independently approve the detach stage separately:

```sh
: "${VERVFY_PRODUCTION_PROJECT_REF:?set approved project ref}"
: "${STALE_AUDIO_TARGET_1:?set private-audit hash:bytes}"
: "${STALE_AUDIO_TARGET_2:?set private-audit hash:bytes}"
python scripts/storage_production_stale_audio_repair.py plan --stage detach \
  --plan-file /secure/path/stale-audio-detach.json \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF" \
  --target "$STALE_AUDIO_TARGET_1" \
  --target "$STALE_AUDIO_TARGET_2" \
  --confirm-storage-writers-paused \
  --confirm-no-alternative-copies
```

Apply with the same arguments plus `apply`, the reviewed
`--approved-sha256 <digest>`, and
`--authorization-expires-at <UTC-expiry-within-15-minutes>`. This is a separate
authorization from registration and migration. Then rerun the read-only
reference and catalog audits. If unchanged, use the new private inventory count
for unregistered catalog-backed paths. Stop if the new audit differs; the CLI
count is not a way to override it.

```sh
: "${VERVFY_PRODUCTION_PROJECT_REF:?set approved project ref}"
: "${EXPECTED_UNREGISTERED_COUNT:?set private-audit count}"
python scripts/storage_production_legacy_registration.py plan \
  --plan-file /secure/path/legacy-registration-plan.json \
  --confirm-project-ref "$VERVFY_PRODUCTION_PROJECT_REF" \
  --confirm-uploads-paused \
  --expected-unregistered-count "$EXPECTED_UNREGISTERED_COUNT"
```

Review the private plan (it contains object paths) and its SHA-256. Independently
approve it, then use the same arguments with `apply`,
`--approved-sha256 <approved-digest>`, and
`--authorization-expires-at <UTC-expiry-within-15-minutes>`. Keep all storage
writers paused. Derive the expected lifecycle inventory after detachment and
registration from the fresh private audit. Do not change the expected count to
make a mismatched plan pass. The registration tool does not
verify provider object existence itself; compare its paths to a fresh,
read-only storage catalog inventory before approving any plan.

After separate approval, run the guarded 0032→0034 migration. The migration
sets existing `reserved_bytes` to NULL, so new reservations remain blocked.
At 0034, freshly plan and independently approve the stale-audio `charge`
stage, then apply it. This records the positive historical `tracks.size_bytes`
values against the held tombstones; it does not claim the files exist or permit
cleanup. This is a new digest and approval from the pre-migration detach stage.

Before resuming writers, use `scripts/storage_inventory_reconcile.py` at 0034:
its read-only plan streams every unknown object twice, requires matching
positive byte counts, SHA-256 and strong ETag, and covers the complete unknown
ledger set. Review and independently approve that plan; apply fills only NULL
charges. The reconciliation scope must match the freshly approved inventory.
Stale tombstones are positively charged separately and excluded from object
reads.
Missing, unreadable, changing, or active objects block reconciliation; leave
writers paused and preserve the fail-closed quota gate until resolved. The
byte-read phase transfers object data and can incur provider egress charges;
approve its cost and duration separately. It performs no provider writes or
deletions.

The repair intentionally leaves owner-specific default privileges unchanged.
Review the observed `postgres`/`supabase_admin` defaults separately before
changing them; do not broaden this repair or alter Supabase-managed defaults
without explicit approval.
