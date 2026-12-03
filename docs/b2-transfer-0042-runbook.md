# 0042 B2 transfer budget release preparation

Status: prepared for review. This runbook and launcher add no production changes
until an operator separately approves and runs the guarded migration. No
production database, Backblaze bucket, service setting, or deployment was
accessed while preparing it.

## Cost and compatibility

Backblaze currently includes the first 10 GB of storage and egress up to 3×
average monthly stored bytes. The monthly average is calculated from byte-hours;
direct egress above the allowance is $0.01/GB. See [Backblaze B2 pricing](https://www.backblaze.com/cloud-storage/pricing).

0042 leaves the B2 bucket cap at 9,000,000,000 bytes and raises the shared
monthly egress ceiling to 27,000,000,000 bytes (3× that storage cap), with a
3,000,000,000-byte daily cap. If all of that traffic were billable direct
egress, its maximum direct-egress line item would be about $0.27 for the month.
The current retained-byte count does not prove the provider's byte-hour average;
other account downloads consume the same free allowance, while other stored
buckets also contribute to its byte-hour average.
So 0042 bounds Vervfy's direct-egress exposure; it does not guarantee a $0 bill
for the whole Backblaze account. Storage and unrelated account charges are
outside this transfer ceiling.

For a strict no-egress-charge requirement, the database ceiling is not enough:
Backblaze applies its free allowance at account level and tracks other account
downloads too. Before enabling the service, an account owner must verify the
Backblaze daily Download Bandwidth cap is set to the approved spending limit
(use $0/day if charges must be prevented) and understand that B2 can reject
downloads after the cap is reached. The B2 cap is provider-side; this migration
does not read or change it. Backblaze describes Caps & Alerts as daily spending
limits, and documents cap-exceeded responses for downloads: [Caps & Alerts](https://www.backblaze.com/docs/en/cloud-storage-create-and-manage-caps-and-alerts), [download errors](https://www.backblaze.com/apidocs/b2-download-file-by-name).
If the whole account must stay charge-free, verify its Storage cap too; the
9 GB Vervfy limit is bucket-specific, while the first 10 GB free storage tier
is account-wide.

The migration preserves the existing B2 database enablement state, the 9 GB
global and 1 GiB per-account storage limits, and provider identity. Production
may have intentionally enabled B2 after the reviewed defaults were installed.
All application, upload, cleanup, scheduled, and ingestion writers must still
be stopped during the migration. Existing transfer rows remain classified as
`legacy`. It does not contact B2.

## Guarded launcher

Run from a trusted local terminal only after reviewing the backup, maintenance
window, writer pause, and recovery plan. Commands below are examples; the
interactive launcher asks for the verified database connection and backup
details. Never pass a connection string or password as an argument.

```sh
python scripts/interactive_b2_migration.py --quota-0042
python scripts/interactive_b2_migration.py --quota-0042 --upgrade
python scripts/interactive_b2_migration.py --quota-0042 --postflight
```

The first command performs source revision and database preflight only. Upgrade
requires a verified backup restored to an isolated database (or the explicit
no-backup risk acknowledgment), stopped-writer confirmation, the exact
0041→0042 phrase, and a fresh short-lived authorization expiry. It takes the
migration advisory lock, drains-checks runtime/cleanup connections, locks the
preservation tables, fingerprints existing rows, and runs DDL plus transactional
postflight in one transaction. Any failed check rolls back the migration and
Alembic revision together. The standalone postflight command is read-only.
Keep writers stopped until it passes and a reviewer has checked the result.

The preservation checks cover users and account-owned rows, listening events,
the derived Wrapped summary in local rehearsal, artist/track artwork and B2
artwork mappings, Supabase storage namespace/object/cleanup/provider quota rows,
B2 objects and held allocations, audio mappings, and existing egress records.
Only the new `egress.purpose` field is excluded from the row fingerprint; every
pre-existing egress row must be `legacy` after upgrade. The artwork mapping
fingerprint uses only the columns allowed by the lifecycle role.

## Local evidence

`tests/test_b2_transfer_migration.py` rehearses 0041→0042 on disposable local
PostgreSQL, checks the account-scoped Wrapped summary and existing artwork,
audio mappings, held allocations, and egress rows, and forces a postflight
failure to prove rollback. This is not evidence about production database
contents, Backblaze byte-hours, or other workloads on the B2 account.
