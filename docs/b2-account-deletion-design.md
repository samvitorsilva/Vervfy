# B2 account-deletion design

Status: implementation draft on an isolated branch. The 0057 migration and disposable PostgreSQL tests are not production-authorized and have not been executed in this environment. Nothing here enables physical deletion, changes production data, or grants provider permissions.

## Current invariants

- B2 object rows and audio/artwork mappings are immutable and protected by database triggers.
- Audio objects are linked through `vervfy_b2.track_objects`.
- Artwork history is linked through `vervfy_b2.artwork_objects`; a NULL `object_id` is a tombstone and is not a provider object.
- A UUID may be represented in both mapping tables. A deletion snapshot must inspect both tables and must not infer that an object is unreferenced from the audio mapping alone.
- Playback/upload S3 transport deliberately blocks deletion. It must remain unchanged.
- Existing `vervfy_storage.cleanup_jobs` is for Supabase-managed Storage and must not be reused for B2.
- `vervfy_storage.recording_claims` has no foreign key to `public.users`; account deletion must remove its tenant-scoped title, artist, duration, and content-hash metadata through a SECURITY DEFINER routine while preserving independent storage cleanup obligations.
- Production cleanup remains disabled by default and requires separate migration-authorized activation.

## Proposed transaction boundary

Account deletion must create durable B2 cleanup obligations in the same database transaction that removes the account's primary rows. It must not perform provider I/O inside that transaction.

Before deleting `User` or its track rows, a database-owned procedure should:

1. Serialize against account-scoped B2 inserts with a shared transaction advisory lock derived from the opaque account ID. The insert guards acquire it before checking that the account still exists; the account-delete trigger acquires it before taking the snapshot. This avoids granting UPDATE/row-lock privileges on the public user table to the deletion owner.
2. Snapshot every `vervfy_b2.objects` row owned by the account, including orphaned rows; independently validate that every non-NULL `track_objects` and `artwork_objects.object_id` reference resolves to an object owned by the same account. Deduplicate objects referenced in both mappings. Ignore NULL artwork tombstones as provider objects.
3. Verify the object owner agrees with the account owner and capture immutable identity: object UUID, owner, expected key derived by the reviewed B2 key rule, expected byte size, digest, and recorded provider version ID.
4. Reject the entire account deletion if any candidate has malformed identity, missing required provider version metadata, unexpected state, or an ownership/reference inconsistency. Never silently skip it.
5. Insert one idempotent B2 deletion-request row per object, linked to a durable account-deletion request ID. A uniqueness constraint must prevent duplicate obligations for the same B2 object.
6. Preserve the immutable B2 objects and mapping history. The request ledger, not mutation of those tables, tracks cleanup progress.
7. Return only after all obligations are committed with the account deletion transaction.

The trigger must not assume that every object has a mapping. The object ledger is the authoritative enumeration of the account's B2 objects; mapping validation is an additional integrity check. The 0057 draft implements this snapshot in a BEFORE DELETE trigger and creates only pending/held obligations; it performs no provider I/O.

## Proposed request ledger

A B2-specific schema/table set should record:

- Request ID and owner ID (opaque owner identifier only; no email or profile data).
- Object UUID, validated provider key, exact recorded version ID, expected size and digest.
- State: `pending`, `leased`, `deleting`, `verifying`, `done`, `retry`, or `held`.
- Attempt count, bounded next-attempt time, lease token/expiry, created/updated timestamps.
- A short enumerated failure category; never persist provider URLs, credentials, or raw exception messages.

The object identity columns must become immutable once inserted. Worker state changes must occur only through narrowly scoped SECURITY DEFINER procedures with a fixed search_path. The worker must not receive direct table DML, account-table access, or access to upload jobs.

## Worker and provider boundary

- Use a new B2-only worker role, separate database URL, and separate S3 client.
- Give its credentials only the bucket-scoped version-list and exact-version deletion permissions required by the reviewed provider API. Do not add deletion to the playback/upload S3 boundary.
- Enumerate every version for the exact validated object key using complete pagination. Reject malformed entries, unexpected keys, duplicate or absent version IDs, unexpected delete markers, and truncated/incomplete results.
- Reconcile the enumerated version set against the recorded version and the account's approved deletion obligation. Never delete unrelated versions.
- Delete each approved version using its exact version ID, then re-list and verify absence. A delete marker is not proof of physical deletion.
- Treat timeout or ambiguous provider responses as unknown: re-list and reconcile before retrying. Do not mark `done` unless absence is independently verified.
- A missing or inconsistent provider object, unexpected additional version, incomplete listing, or reference conflict becomes `held`, not success.

## Account endpoint behavior

- Revoke sessions first, as the current endpoint does.
- Clear/fence the in-process B2 playback cache before account data is removed; cache invalidation failure must be observable and should fail closed for the deletion workflow.
- Create the B2 deletion request transactionally with account-row deletion.
- Return a status that distinguishes “account records deleted; B2 cleanup pending” from “physical B2 deletion verified.” Never represent queue creation as completed physical deletion.
- Browser offline caches on other devices and provider backups/logs remain separate retention topics; this worker cannot reach other devices or provider backup systems.

## Required tests before enabling anything

1. Snapshot captures audio-only, artwork-only, and objects present in both mappings exactly once.
2. NULL artwork tombstones do not become object deletion requests.
3. Orphaned owner objects are either safely captured or cause a documented held outcome; they are never silently omitted.
4. Cross-owner references, mismatched owner IDs, missing versions, malformed keys, and unsupported states abort/hold.
5. Account deletion and request creation are atomic: either both commit or neither does.
6. Duplicate account deletion requests are idempotent.
7. Worker cannot read users, tracks, account tables, or upload jobs; cannot activate the gate; and cannot mutate immutable object/mapping tables.
8. Version listing pagination, delete markers, extra versions, wrong bucket/key/version, and provider errors fail closed.
9. Retries, lease expiry, stale tokens, worker crashes, and ambiguous delete outcomes are reconciled safely.
10. Production migration authorization, exact revision/count checks, preflight/postflight ACL checks, and default-closed gate are covered.

## Activation policy

No production deletion worker should run until the migration, worker, provider permissions, integration tests, staging rehearsal, operational monitoring, and privacy-policy wording have been reviewed. The gate must be created closed. No migration or deploy should activate it implicitly.

## Implementation findings from the current code

- The existing B2 rollout runner, `scripts/storage_production_b2_migration.py`, is intentionally scoped to the historical `0039_b2_artwork_mappings` → `0040_atomic_artwork_tombstones` rollout. Do not repurpose it for account deletion.
- The account-deletion migration is drafted as forward-only revision `0057_b2_account_deletion_outbox` after `0056_managed_storage_cleanup_gate`. The main production runner now recognizes repository head 0058 (58 migrations) so existing 0056 preflight checks remain usable, but it deliberately does not authorize upgrades to 0057 or 0058. The historical B2 rollout runner remains unchanged.
- The existing B2 mapping insert functions do not all take a common owner lock. The 0057 draft adds BEFORE INSERT guards on `vervfy_b2.objects`, `track_objects`, and `artwork_objects`, plus a BEFORE DELETE trigger on `public.users`. All four acquire the same account-scoped transaction advisory lock. The insert guards then verify that the account still exists. This gives a shared serialization point without granting the deletion owner row-lock privileges on `public.users` or changing immutable mapping rows.
- Snapshot every row in `vervfy_b2.objects` for the owner, not merely objects reachable through mappings. Separately validate all non-NULL mapping references against that complete owner-scoped set; NULL artwork tombstones are history only. A held object has no provider version ID and must become an explicit held obligation, never a successful deletion.
- The current `/api/account` endpoint revokes sessions before deleting records, but it clears the B2 playback cache only after the database deletion and silently logs cache-clear errors. The B2 deletion flow must move cache fencing before the account transaction and make failure visible; the existing best-effort logout helper should not be reused as proof of deletion safety.
- The current account transaction deletes tracks before deleting the user. The B2 enqueue procedure must run after locking/confirming the user and before any track or user rows are removed, in the same transaction. It must be idempotent so a retry after a committed account deletion can report the existing cleanup request without attempting to recreate account rows.
- The migration must not grant the worker any direct access to `public.users`, `public.tracks`, upload jobs, or the immutable B2 tables. A separate login role/credential and separate B2 delete-capable S3 client require explicit infrastructure provisioning; SQL migration alone cannot safely create or distribute those credentials.


## Retained account-linked metadata

The deletion outbox intentionally preserves technical evidence while physical
cleanup is pending. This is separate from deleting the user's account content.
The current production B2 egress ledger is immutable and stores owner ID, byte
count, charge timestamp, and purpose. The B2 object/mapping ledgers and Supabase
object/cleanup-job ledgers also preserve internal owner identifiers and object
metadata. These records must not be silently purged: they support usage
accounting, ownership reconciliation, and proof that cleanup obligations were
completed. However, they remain account-linked technical metadata and need an
explicit retention/anonymization policy. Complete erasure must not be claimed
until that policy is documented and implemented, including the retention period
and conditions for irreversible owner-ID anonymization.

## Account-delete trigger and concurrency contract

The account deletion code already locks the `public.users` row `FOR UPDATE` and deletes the user last in its transaction. A `BEFORE DELETE ON public.users` trigger can therefore create the cleanup request atomically without changing the ordering of the existing Python deletion routine. It sees the complete B2 object ledger and immutable B2 mappings even though `public.tracks` rows have already been deleted.

To serialize against concurrent B2 creation, add narrowly scoped BEFORE INSERT triggers on `vervfy_b2.objects`, `track_objects`, and `artwork_objects`. Each trigger and the account-delete trigger acquire the same transaction-scoped advisory lock derived from the owner ID. Insert triggers then confirm the account still exists and reject the insert otherwise. The account-delete trigger takes that lock before its snapshot. Advisory-lock hash collisions can only serialize unrelated accounts; they cannot bypass the lock. Test lock ordering against the existing B2 policy-row quota lock and all three insertion paths; deadlocks or missing account rows must abort the account deletion, never produce a partial request.

The B2 account-delete trigger should be inert when no B2 objects exist, and it must not call the provider. Its transaction inserts the durable request rows only. Cache fencing remains an application-level precondition before the SQL account deletion transaction.


## Migration prerequisites confirmed against the current schema

- `vervfy_b2.objects` has only two ledger states: `held` and `ready`. A held row has no provider `version`; it cannot be reported as physically deleted. It must be snapshotted as `held` and kept out of automatic deletion until a separate reconciliation process can prove what exists at the provider.
- Both audio and artwork use the same object ledger. Audio references are in `track_objects(owner,track_id,object_id)`; artwork history is in `artwork_objects(owner,track_id,object_id,revision)`. Artwork reset history uses NULL `object_id` tombstones. The request snapshot must enumerate the ledger once and validate every non-NULL mapping reference against it.
- The existing `storage_cleanup_worker` is already authorized for the unrelated Supabase managed-Storage cleanup capability. Reusing it for B2 would combine two independent destructive authorities and is not acceptable. B2 requires a separately provisioned login worker role and credentials, with no membership path to the Supabase cleanup role and no direct table DML.
- The production migration principal is deliberately not a superuser. The new owner/worker roles and the migration principal's exact membership path must be provisioned and reviewed before the migration can run; the migration should verify exact role attributes and memberships and fail closed rather than create or elevate roles.
- The disposable PostgreSQL test harness already exists in `tests/test_b2_production_migration_runner.py` and reuses `tests/test_staging_migrations.py` fixtures. The new tests should extend that harness rather than invent a separate test database setup.
- The production runner's authorized production target remains `0056_managed_storage_cleanup_gate`. It now accepts the repository's 0058 head for chain validation (58 migrations), while 0057 and 0058 remain excluded from production upgrade authorizations. The historical 0039→0040 B2 runner remains unchanged.


## Outbox state-machine refinement

The 0057 draft now includes the item lifecycle required by a future isolated worker:
`pending`, `leased`, `deleting`, `verifying`, `retry`, `done`, and `held`.
Lease states require both a lease token and expiry; non-lease states must clear both.
A row cannot enter `done` unless `verified_absent_at` is populated, and a source
object recorded as `held` cannot enter the automatic deletion states. Attempts,
bounded failure categories, retry time, and queue/expired-lease indexes are stored
without persisting provider exception text or credentials.

A new disposable PostgreSQL test module provisions the dedicated roles only inside
its local test cluster, upgrades through 0057 using the required migration login,
and covers audio/artwork deduplication, orphan objects, NULL artwork tombstones,
held-object protection, account-delete rollback atomicity, rejection of post-delete
inserts, and the closed gate/worker ACL. These tests have been authored but have
not yet been executed; concurrency, full lease/retry behavior, and provider
version-list/delete/verification tests remain outstanding.

## 0057 outbox migration draft

The isolated branch now contains `alembic/versions/0057_b2_account_deletion_outbox.py`. It requires pre-provisioned, least-privilege `vervfy_b2_deletion_owner` (NOLOGIN) and `b2_deletion_worker` (LOGIN) roles, checks their exact membership graph, creates a default-closed B2 deletion gate, and creates request/item tables. A BEFORE DELETE trigger on `public.users` snapshots all owner ledger objects in the same transaction; held objects are recorded as held, ready objects become pending obligations. Insert guards on the object and mapping tables share an owner-scoped transaction advisory lock with the account-delete trigger, preventing concurrent inserts from escaping the snapshot. The migration does not grant the worker table access or provide provider deletion procedures.

This is an implementation draft, not yet approved for production: the production migration runner recognizes the 0058 repository head for existing 0056 checks, but does not authorize either new migration. A new disposable PostgreSQL test class now reuses the staging fixture at 0056, provisions the exact deletion-owner/worker roles, models the production migration login and ownership of trigger-target tables, and adds tests for ready/held snapshots, account-delete rollback, late inserts, concurrent insert/delete serialization, and absence of direct worker/runtime outbox access. These tests have been added but have NOT been executed. The dedicated deletion owner must be pre-provisioned with USAGE on public; the migration verifies this rather than assuming the migration login can grant it. Gate verification runs under the dedicated owner role so FORCE RLS and its narrow grants are respected. The migration must not be applied until the disposable PostgreSQL tests run and pass, and the migration/runner receive a full static and runtime review.

## Additional account-data deletion finding

- The `/api/account` endpoint now revokes sessions and fences the local B2 playback cache before deleting account rows; failure to fence stops the deletion. Best-effort cache clearing remains appropriate for logout, not account erasure.
- The account transaction explicitly deletes tenant-scoped `vervfy_storage.recording_claims`, which has no user foreign key. Its metadata must not survive account deletion; the immutable storage-object and cleanup-obligation ledgers remain separate retained records for provider reconciliation.
