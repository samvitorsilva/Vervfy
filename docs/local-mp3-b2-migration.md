# Local MP3 recovery to B2

`scripts/recover_local_mp3_to_b2.py` restores missing B2 audio and eligible
embedded covers from local original MP3s. The older
`scripts/migrate_local_mp3_to_b2.py` entry point remains available. Neither
entry point calls Supabase Storage. The script never inserts or replaces tracks,
or changes track IDs, owners, listening history, favorites, or playlists.
Publishing a B2 artwork sidecar advances the track's `media_version` as a
concurrency fence, but leaves `cover_source`, `has_cover`, `cover_data`,
`cover_path`, and `cover_url` unchanged. User covers are skipped. A prior
embedded cover may be copied even when its managed Supabase reference is
present; an existing inline cover is eligible only when its normalized image
matches the MP3 artwork. Original files and Supabase objects remain retained;
no cleanup API is called. This does not enable B2 or change playback routing or
account allowlists.

## Input and dry run

For a fresh exact-hash match against a local library, provide the account ID and
source directory. This includes healthy B2 audio tracks in cover inspection,
while keeping audio upload candidates separate:

```sh
python scripts/recover_local_mp3_to_b2.py \
  --owner account_id --source-root /path/to/originals --dry-run
```

The script uses a read-only tenant-scoped snapshot and SHA-256 matching. It
reports unmatched files, duplicate local copies, ready audio, missing audio,
recoverable embedded covers, and projected additional B2 storage and
verification egress. Exact remaining quota is not exposed through the
tenant-scoped runtime API; apply-time reservations enforce it.

For a separately reviewed fixed batch, supply a JSON array. Each entry
identifies the account, existing track ID and original file relative to a
source root:

```json
[
  {
    "owner": "account_id",
    "track_id": "<64-character lowercase SHA-256 of the original MP3>",
    "file": "album/song.mp3"
  }
]
```

The actual file hash must equal the existing track ID. Re-encoded files or files
with changed ID3 tags fail validation. Paths escaping the source root, empty
files, files over 64 MiB, and duplicate account/track entries are rejected.
Matching by filename/title is intentionally unsupported.

Set `LOCAL_MP3_MIGRATION_DATABASE_URL` explicitly. No `.env` or application
database configuration is loaded. The connection must use the tenant-scoped
`app_runtime` database role. The role also needs EXECUTE access to existing B2
functions and the narrow `has_held_track_artwork(text)` function from migration
`0043_read_track_artwork_holds`. That function reports only whether the current
tenant's specified track has a held artwork allocation. Private B2 objects,
mappings, and quota tables are never read directly. The script does not
provision grants or change schema.

```sh
python scripts/recover_local_mp3_to_b2.py \
  --manifest migration.json --source-root /path/to/originals \
  --batch-size 100 --offset 0 --dry-run
```

Dry run is the default. It uses read-only database transactions, checks local
hashes, tenant-scoped ready mappings, and held artwork state, and constructs no
B2 client. A held cover allocation blocks audio and artwork recovery for that
track before any provider call. Healthy
B2 audio and covers are reported as `already_ready`; missing audio is
`would_migrate`; eligible embedded covers are `would_restore`. Quota admission
is advisory in dry run. Apply rechecks and atomically enforces the existing
storage and verification-bandwidth quotas through B2 reservation functions and
database triggers. No bytes are reserved and no egress is charged during dry
run. Retained Supabase bytes continue to count alongside new B2 objects.

## Apply and recovery safeguards

Apply is explicit and requires dedicated
`LOCAL_MP3_MIGRATION_B2_KEY_ID` and
`LOCAL_MP3_MIGRATION_B2_APPLICATION_KEY` credentials, plus a private local
journal file:

```sh
python scripts/recover_local_mp3_to_b2.py \
  --manifest migration.json --source-root /path/to/originals \
  --journal-file /path/to/recovery-state.json --apply
```

The script checks that the database role is `app_runtime` before proceeding.
Only missing variable names are reported; credential values are never printed.
B2 must already be enabled by existing database policy. B2 upload, version
verification, quota enforcement, and artwork publication use the existing
`b2_storage.py` and `b2_s3.py` infrastructure. No Supabase Storage request is
made.

The journal is locked for the run, created with mode `0600`, and durably records
an embedded-cover upload attempt before provider I/O. A later run skips a
matching ready cover or stops for reconciliation if an earlier attempt is
uncertain; it will not allocate another cover object automatically. Keep the
journal with the reviewed manifest. Audio uses the existing unique per-track
reservation and is never uploaded a second time after an uncertain first
attempt. Neither path deletes, refunds, overwrites, or automatically reallocates
retained objects.

Each result has a stable status and sanitized reason code. `migrated` means one
audio allocation was uploaded, version-pinned, hash and size verified, and then
published to the existing track. `restored` means an embedded cover passed the
existing B2 reservation, upload verification, quota, and publication steps.
`needs_reconciliation` means an earlier retained allocation cannot be safely
resumed through the tenant-scoped runtime API. Failed items return nonzero; the
manifest order, offsets, and database ledger support controlled resumption.

## Local verification

`tests/test_local_mp3_b2_migration.py` uses a disposable PostgreSQL cluster and
mock B2 only. It covers source validation, dry-run isolation, runtime-role
permissions, tenant isolation, concurrency, idempotency, uncertain allocations,
quotas, the local artwork journal, and unchanged track history, favorites, and
playlists. No recovery run is performed as part of implementing this script.
