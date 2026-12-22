# Read-only local MP3 manifest

Run `scripts/generate_local_mp3_manifest.py --source-root /path/to/originals --owner account_id`.
Set `LOCAL_MP3_MIGRATION_DATABASE_URL` explicitly to the intended PostgreSQL database.
No application configuration or `.env` is loaded. The existing database role must
have SELECT access and visibility into the account's tracks and B2 mappings and
objects. The generator does not grant privileges or create schema.

The command prints a JSON report to stdout. Its `manifest` array has the
`owner`, `track_id`, and source-relative `file` fields accepted by the existing
migration runner. Capture or extract that array separately if needed. No files
are written by the generator, and it has no apply/upload mode. All database
reads use a read-only, repeatable-read transaction that is rolled back.

MP3 extensions are case insensitive. Files are hashed incrementally with SHA-256
and matched only against the selected account's track IDs. Symlink files are
reported as invalid; symlink directories are skipped. Directory traversal errors
abort the report. Empty, oversized (over 64 MiB), missing legacy storage paths,
and conflicting track sizes are ineligible. Duplicate eligible hashes produce
one manifest entry, chosen in deterministic traversal order.

`already_migrated` lists matching ready B2 mappings; other existing mappings
appear in `needs_reconciliation`. Neither is included in the manifest. Unowned
or unknown hashes appear in `unmatched`. `total_bytes` counts all successfully
hashed MP3 files, including duplicates and excluded files; `manifest_bytes`
counts only the unique eligible files. `counts` summarizes each category.

Exit status is 0 for a completed report, 1 if invalid files or mappings requiring
reconciliation exist, and 2 for input/database/scan failure. Unmatched files do
not cause failure. Results are a snapshot, not upload authorization or a quota
check. Keep the source tree stable while scanning; changed files need a rescan.

Verification: `.venv/bin/python -m pytest -q tests/test_local_mp3_manifest.py`.
Tests use temporary local files and mocked SQL only.
