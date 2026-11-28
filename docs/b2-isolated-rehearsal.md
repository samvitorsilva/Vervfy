# B2 Phase 2: isolated adapter rehearsal

Status: code and offline tests prepared; no B2 account, bucket, key, live upload,
browser playback, or CORS validation has been performed. This is the first
Phase 2 slice, not a completed integration or a production-ready provider.

The standalone tool under `tools/b2_rehearsal` does not register B2 with
`storage_providers`, alter the application, modify migrations, or change
Supabase's default behavior. It is based on the Phase 1 branch and can be
reviewed separately without changing PR #33.

## What is implemented

- Explicit B2 endpoint and test-bucket validation; only buckets named
  `vervfy-b2-test-...` are accepted. Explicit application credentials only, with
  no AWS default credential discovery. Live calls require
  `VERVFY_ENVIRONMENT=b2-rehearsal`, matching bucket confirmation, and no database
  or Supabase configuration in the process.
- A generated one-second WAV tone, rather than user music.
- A durable SQLite ledger confined to this standalone experiment: default
  8 MiB total / 4 MiB per synthetic tenant / 2 MiB per object. A write is charged
  and committed before network I/O. Admissions serialize across processes.
  Every failure remains charged; nothing refunds or deletes a reservation.
- Bucket privacy and full historical-version inventory checks before PUT.
  Unknown objects, multiple versions at one key, delete markers and paginated
  inventory fail closed. The test bucket must be dedicated to this tool and
  have no external writers, lifecycle rules or replication.
- Exactly one PUT per new allocation and a random key. Automatic retries,
  endpoint redirects and operations other than the required read/write calls
  are blocked. Uploads are read back by exact version and verified by length
  and SHA-256 before becoming ready. ETags are not trusted as SHA-256 checksums.
- Account-scoped access to ready allocations; exact-version GET, checked byte
  ranges, and local SigV4 signing of GET URLs valid for 1–300 seconds. URLs
  request private/no-store responses and are never printed by the smoke tool.
- Five-second SDK connection/read inactivity timeouts and a cooperative
  30-second read-verification deadline. This is **not** the application's hard
  asynchronous wall-clock deadline; a strict whole-operation cancellation
  boundary is still required before runtime integration.
- No delete or bucket mutation operation. SQLite is not the application's
  PostgreSQL quota ledger and must never be substituted for it in the app.

B2 documents versioned buckets and exact-version GETs. The documented PUT
headers do not establish create-only conditional-write support. Consequently,
this experiment does not claim to implement the application's create-only
provider contract: it uses fresh, separately charged keys and pins the resulting
version. Do not remove the existing application's create-only protection.

## Local setup (no B2 account needed)

From the repository root, create a separate Python 3.12+ environment and install
only this tool's hash-locked dependencies:

```sh
python3 -m venv .venv-b2
.venv-b2/bin/python -m pip install --require-hashes -r tools/b2_rehearsal/requirements.lock
.venv-b2/bin/python -m pytest -q tools/b2_rehearsal/test_adapter.py
.venv-b2/bin/python -m tools.b2_rehearsal.run --help
```

The tests use botocore Stubber with synthetic keys. They do not contact B2 or
create any cloud resources. The dedicated CI workflow runs only these offline
tests and receives no storage credentials.

## Test-bucket setup (when ready)

1. Create a **new private bucket**, named `vervfy-b2-test-` followed by a unique
   suffix. Record the region and S3 endpoint. Do not reuse any Supabase or music
   bucket. Keep it empty and dedicated to this rehearsal; disable lifecycle
   expiration, replication and external writers.
2. Create a short-lived standard application key restricted to that bucket.
   The operations need `listBuckets` for GetBucketAcl, `listFiles` for
   ListObjectVersions, `readFiles` for exact-version GET, and `writeFiles` for
   PUT. Omit delete and bucket-write capabilities. Do not use the master key or
   an account-wide key. The script addresses its bucket directly and does not
   require ListBuckets or `listAllBucketNames`. The bucket restriction matters;
   the name prefix alone is not proof of isolation.
3. Put the key ID and secret in local environment variables named
   `B2_REHEARSAL_KEY_ID` and `B2_REHEARSAL_APPLICATION_KEY`. Use a secret manager
   or a private shell prompt; never paste them into chat or commit an env file.
4. Use a clean shell with **no** database or Supabase settings. Set
   `VERVFY_ENVIRONMENT=b2-rehearsal`; unset conflicting `ENVIRONMENT`. Generate
   one UUID for the namespace and retain it for all uses of this bucket/ledger.
5. Retain one ledger file for the entire bucket. Do not delete, replace, copy
   back, or reset it to get more space. A missing ledger against an existing
   bucket blocks subsequent uploads as unknown inventory. Each invocation
   creates another charged synthetic object; do not repeatedly retry failures.

Example command, after replacing the bucket, region and namespace:

```sh
.venv-b2/bin/python -m tools.b2_rehearsal.run \
  --region us-west-004 \
  --bucket vervfy-b2-test-YOUR-LOWERCASE-SUFFIX \
  --namespace YOUR-PERSISTENT-UUID \
  --ledger ./b2-rehearsal.sqlite \
  --confirm-test-bucket vervfy-b2-test-YOUR-LOWERCASE-SUFFIX
```

The command sends only its generated tone. It verifies upload read-back and a
44-byte range, then constructs a signed URL locally. A success does **not**
prove that a browser can play or seek the object, or that its signed URL expires
correctly at the provider. The current CLI deliberately does not expose a URL.

## Remaining gates before Vervfy uses B2

- Run the private-bucket rehearsal and record actual B2 response/version/range
  behavior. Check an unsigned GET is denied and the signed URL works and expires.
- Configure S3 CORS for the exact isolated browser origin, GET/HEAD and Range;
  expose Content-Length, Content-Range, Accept-Ranges and ETag. Test OPTIONS,
  playback, seeking and expiration in a browser. Do not grant wildcard origins
  or browser uploads merely to pass playback tests.
- Review billing settings and provider caps separately. This small ledger limits
  this tool's retained bytes; it is not an account-level spending or egress cap.
- Design the next additive PostgreSQL migration: retain every existing Supabase
  binding; add separate B2 namespaces and immutable object version IDs; charge
  every attempted version against provider/global/tenant ceilings; keep tenant
  authorization and held/unknown-completion behavior. The Phase 1 schema still
  permits only Supabase and one namespace.
- Connect dispatch, signed playback, offline caching, transaction admission and
  hard network deadlines only after those invariants are tested. Live production
  enablement remains a separately reviewed step. Existing songs stay in place.

## References checked 2026-11-28

- [B2 S3 API and versioned bucket behavior](https://www.backblaze.com/apidocs/introduction-to-the-s3-compatible-api)
- [B2 PUT and documented request headers](https://www.backblaze.com/apidocs/s3-put-object)
- [B2 exact-version GET](https://www.backblaze.com/apidocs/s3-get-object)
- [B2 application key capability mapping](https://www.backblaze.com/docs/cloud-storage-s3-compatible-app-keys)
- [B2 CORS rules](https://www.backblaze.com/docs/cloud-storage-cross-origin-resource-sharing-rules)
