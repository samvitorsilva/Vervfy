# B2 account-deletion design

Status: design only. This document does not enable deletion, alter production data, or grant provider permissions.

## Current invariants

- B2 object rows and audio/artwork mappings are immutable and protected by database triggers.
- Audio objects are linked through `vervfy_b2.track_objects`.
- Artwork history is linked through `vervfy_b2.artwork_objects`; a NULL `object_id` is a tombstone and is not a provider object.
- A UUID may be represented in both mapping tables. A deletion snapshot must inspect both tables and must not infer that an object is unreferenced from the audio mapping alone.
- Playback/upload S3 transport deliberately blocks deletion. It must remain unchanged.
- Existing `vervfy_storage.cleanup_jobs` is for Supabase-managed Storage and must not be reused for B2.
- Production cleanup remains disabled by default and requires separate migration-authorized activation.

## Proposed transaction boundary

Account deletion must create durable B2 cleanup obligations in the same database transaction that removes the account's primary rows. It must not perform provider I/O inside that transaction.

Before deleting `User` or its track rows, a database-owned procedure should:

1. Lock the account row and serialize against account-scoped B2 mapping changes using the same lock order as the B2 reservation procedures.
2. Read every distinct ready/held B2 object owned by the account that is reachable through either `track_objects` or non-NULL `artwork_objects.object_id`.
3. Verify the object owner agrees with the account owner and capture immutable identity: object UUID, owner, expected key derived by the reviewed B2 key rule, expected byte size, digest, and recorded provider version ID.
4. Reject the entire account deletion if any candidate has malformed identity, missing required provider version metadata, unexpected state, or an ownership/reference inconsistency. Never silently skip it.
5. Insert one idempotent B2 deletion-request row per object, linked to a durable account-deletion request ID. A uniqueness constraint must prevent duplicate obligations for the same B2 object.
6. Preserve the immutable B2 objects and mapping history. The request ledger, not mutation of those tables, tracks cleanup progress.
7. Return only after all obligations are committed with the account deletion transaction.

The procedure must also account for B2 objects owned by the account that are not currently reachable through a track mapping, if the schema permits such objects. It must not assume that every object has a mapping.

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
