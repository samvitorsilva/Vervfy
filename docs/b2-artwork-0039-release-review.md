# B2 artwork 0039 release review

Status: **integration prepared; artwork remains disabled**. This review is
limited to repository code and isolated validation. No production database,
Render service, B2 bucket, or Supabase project was accessed or changed.

## Integration contract

- The frontend continues to use `/api/tracks/{id}/cover` for display, upload,
  and remove. That route requires an authenticated user and verifies track
  ownership. When the artwork flag and account gates pass, it reads the latest
  ready B2 revision. Otherwise it preserves the existing Supabase/inline cover
  behavior. Responses are same-origin and private; B2 bytes are not exposed by
  public object URLs.
- Cover uploads through the existing editor route are normalized and stored as
  WebP in B2 when the artwork path is enabled. B2 quota exhaustion fails closed;
  it cannot be bypassed by silently moving that request to Supabase. Other B2
  failures may use managed Supabase storage, which remains separately quota
  enforced. Album-wide cover updates continue to use the existing managed
  Supabase path.
- B2 audio tracks can recover embedded art through the existing cover recovery
  action and automatically during B2 upload ingestion. Reading B2 audio to
  extract that art charges its complete size against egress before object read,
  then verifies the stored version, byte length, and digest. If artwork is
  disabled while B2 audio is active, embedded recovery uses managed Supabase
  storage; it does not put artwork into inline database storage.
- The browser cache is account-scoped, bounded, private, and populated through
  the authenticated cover endpoint. Upload, remove, and embedded recovery
  invalidate that account/track cache before the UI reloads. This gives another
  device the current server revision after its own authenticated request. The
  backend includes the track's `media_version` in the same-origin cover URL, so
  a later library sync on another device gets a new cache key after a cover
  change.

## Safe replacement and quotas

0039 uses append-only revisions, not an update or delete path. A new upload
reserves storage and records a fresh mapping. The last ready revision remains
visible until the new object is verified and ready; a failed or ambiguous
attempt stays retained and charged without hiding the prior ready image. Once a
new revision becomes ready it is selected for display. Removal inserts a
null-object tombstone; lookup ignores all earlier revisions, without deleting
any B2 bytes or refunding storage. Re-upload after removal appends a revision
after the tombstone and becomes visible only when ready.

Image uploads accept JPEG, PNG, WebP, and AVIF sources up to 12 MiB and 20
million pixels. They are oriented, converted to RGB, resized to at most
2048×2048, and encoded as WebP up to 8 MiB. The database keeps its 64 MiB
per-object hard ceiling and shares retained and egress budgets with audio.
Exhausted quotas remain hard failures. No retry overwrites an existing key;
uncertain attempts retain their allocations.

## Migration, locking, deployment

0039 is exactly `0038_b2_direct_upload` → `0039_b2_artwork_mappings`, guarded by
the dedicated migration runner. It adds the artwork mapping table, protected
procedures, immutable guards, and image content types. Existing audio object
rows, B2 audio mappings, Supabase track columns, Supabase files/references,
provider bindings, and shared quota policy are preserved. The migration is
forward-only.

The content-type constraint replacement takes a strong lock on the existing
B2 object ledger and validates rows while the migration transaction is open.
The runner drains writers, but readers may queue. The current workspace has no
disposable PostgreSQL server available for a representative lock benchmark, so
there is no measured duration to report. A production-sized isolated clone
measurement is a release gate; the detailed procedure is in
[`b2-production-preflight.md`](b2-production-preflight.md). Do not treat a tiny
unit fixture as lock evidence.

Keep `VERVFY_B2_ARTWORK_ENABLED=0` throughout migration, deployment, and
validation. B2 itself remains disabled during the migration and postflight with
an empty allowlist. If B2 audio is active, plan its brief migration pause and
restore its exact prior settings after the runner passes. Keep Supabase audio
and provider settings unchanged. Only a separately approved artwork canary may
enable artwork after end-to-end private-bucket, quota, isolation, cache, and
failure checks pass.

## Rollback

For an application issue, disable artwork and restart through the release
process. Keep migration 0039 and all retained rows, objects, and quota charges.
Do not downgrade or physically delete artwork. Preserve the prior B2 audio
configuration and all Supabase data/settings. If postflight reports drift, stop
and prepare a reviewed forward repair while artwork remains disabled.
