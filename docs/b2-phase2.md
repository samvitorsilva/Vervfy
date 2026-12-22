# Phase 2: disabled B2 implementation

Based on PR #33 head `27d48073269d09d346eee7e5e5a67856bb224594`.
Supabase remains the default generic provider; `get_provider("b2")` remains
fail-closed. A separate B2 adapter and its routes are default-off. Startup only
constructs the adapter when `VERVFY_B2_ENABLED=1`, exactly one account is
allowlisted, and the explicit credentials and signing key pass validation. The
database policy is a separate required gate and starts disabled. Without an
adapter, B2 routes fail closed. An isolated copy endpoint accepts only
byte-identical audio for an already-owned track; it never changes the existing
Supabase track reference. Revision 0037 prepares a production namespace,
immutable track/object mapping and scoped database procedures. `app_runtime`
receives procedure grants only, with no direct B2 table access. This is not a
globally enabled or live-validated B2 rollout.

## Supabase HTTP 402 degraded mode

Startup always performs the Supabase private-bucket verification when Supabase
Storage is configured. Only HTTP 402 from that probe enters degraded mode: the
application can start, but Supabase reads, signed URLs, and writes fail closed
for that process. Uploads are rejected before a retained-byte reservation, and
the existing Supabase objects and references are not changed. There is no
fallback from an existing Supabase path to B2 or inline database audio.

The probe remains a strict privacy check. A public bucket, malformed metadata,
HTTP 401/403, or any other probe/network error still blocks startup. A separate
B2 adapter may continue only through its own explicit single-account startup
gates, private ACL and object-inventory checks, owner checks, and database quota
policy. Supabase degradation does not alter or bypass those checks.

## Destination and limits

The adapter and database pin bucket `vervfy-aiudio`, region `us-east-005` and
endpoint `https://s3.us-east-005.backblazeb2.com`. Production application objects
use `media/<uuid>`. Disposable provider validation remains isolated under
`validation/<uuid>/tone.wav`. No production configuration, credentials or existing
objects were changed.

| Admission | Hard policy maximum/default |
| --- | ---: |
| B2 retained storage | 9,000,000,000 bytes (9 decimal GB) |
| B2 retained storage per account | 157,286,400 bytes (150 MiB) |
| Single upload | 67,108,864 bytes (64 MiB) |
| B2 download payload per UTC day | 250,000,000 bytes |
| B2 download payload per UTC calendar month | 1,000,000,000 bytes |
| Per account per UTC day | 100,000,000 bytes |
| Per account per UTC calendar month | 500,000,000 bytes |
| Signed application playback lease | 60 seconds maximum |

Administrators may configure lower limits within database check constraints. The private
PostgreSQL ledger commits reservations before network I/O and serializes admission
through a singleton row lock at READ COMMITTED. Upload failures, lost responses,
verification failures, failed reads and client disconnects receive no refunds.
All object states count. No automatic retry, multipart upload or deletion API is
exposed. Retention triggers also reject DELETE/TRUNCATE and identity/version edits.
A failed transaction commits neither a partial reservation nor a charge.

Both providers check combined retained bytes under the global quota row lock.
The aggregate limit is the lower of the configured installation limit and 9 GB.
The aggregate tenant limit and each provider's own limits also apply.

## S3 I/O, playback and offline downloads

`b2_s3.build_s3_transport` uses explicit credentials only, SigV4, path addressing,
3-second connection and 5-second socket read timeouts, no proxy/environment credential
discovery and one SDK attempt. Event guards reject endpoint/bucket escapes,
redirect/retry sends, deletion, ACL mutation and multipart operations. Optional SDK
dependencies are hash-locked separately; application runtime dependencies stay intact.
There is no client construction at startup. Do not log keys or playback URLs.

Uploads get a newly allocated random UUID key once, are charged permanently, check
private bucket ACL and complete version inventory, and require exact-version
SHA-256 read-back before becoming ready. Unknown historical versions, duplicate
versions, delete markers and truncated inventories block PUT. An ambiguous PUT is
never retried with the same key. No create-only conditional PUT capability is
assumed from S3 compatibility; immutable random allocations and single sends avoid
reusing application keys. Other writers to the bucket must be prohibited before
live validation; local accounting cannot constrain external writes or reads.

Private signed **application** URLs bind owner, object, exact version, expiry and
playback/offline purpose using a dedicated HMAC key. Every HTTP request requires a
current authenticated session and ownership lookup. Every replay, seek, full read
and upload verification is charged before S3 GET. Direct B2 presigned bearer URLs
are deliberately never returned: replay outside the application would defeat
bandwidth admission. S3 GET itself is privately authenticated with SigV4.

Single, open-ended and suffix Range requests are normalized to bounded ranges.
The adapter requires matching 206, Content-Range, length and version and closes
response bodies on success and failure. Invalid/unsatisfiable ranges return 416
only after ownership/signature checks. Full downloads additionally verify SHA-256.
Responses preserve audio content type, Accept-Ranges and private/no-store headers.

Revision 0037 reserves a track mapping and B2 object in one database transaction,
after confirming the track belongs to the current account. Playback can see the
mapping only after exact-version verification marks the object ready. It keeps
this mapping in the private schema without changing existing Supabase track columns. The track
lease router uses the existing `/api/tracks/{id}/playback-lease` player contract
and the application session resolver. Byte requests recheck the current session
and the lease's issuing session. The player renews the same-origin B2 lease
15 seconds before expiry. B2 offline audio and covers use
AES-GCM with account, track and field as authenticated data. Local logout discards
the browser key. Previously saved Supabase downloads retain their existing format.

Budget scope is object payload admitted by the application, not HTTP/TLS overhead,
ACL/inventory metadata, or unrelated provider traffic. A malformed server response
may deliver a one-byte overflow probe before rejection. Socket deadlines plus a
cooperative 30-second body-read deadline do not establish a hard whole-operation
wall-clock bound. Before live validation, verify private/unsigned denial, actual
version/Range behavior, restricted key permissions, provider-side budget controls
and cancellation/deadline behavior against a separately authorized isolated bucket.
No live validation is part of this change.

## Migration and validation

Revision `0036_b2_disabled` adds the private B2 schema and combined quota trigger.
Revision `0037_b2_track_runtime_api` adds disabled track mapping, scoped database
procedures, and the `media/` application namespace. Both preserve Phase 1
namespaces, existing object rows, account data, references, quota policies and
physical cleanup barriers. New tables have FORCE RLS and scrubbed default table
grants. `app_runtime` has no direct B2 table grants. The production runner
recognizes the exact additive source chain while retaining its explicit 0034 target
and database pre/postflight gates. Nothing applies migrations on startup.

New tests cover mocked S3 parameters, signatures, ownership, session revocation,
Range/size/version/checksum rejection, full offline downloads, retained unknown
uploads, endpoint/retry/delete guards, PostgreSQL RLS/ACL, migration preservation
and concurrent quota admissions. A separate `b2-critical` CI job exercises those
with existing security, session, playback, storage and migration regressions.
Existing CI jobs and browser assertions remain active and unchanged.

Local S3 mock/SDK tests passed (12 tests). The filesystem sandbox rejects Unix
socket bind; PostgreSQL startup and threaded TestClient cannot execute there.
Security/audio unit regressions also passed locally (34 tests including 9 B2 mocks).
Socket-dependent validation is delegated to ordinary GitHub CI with synthetic
credentials and disposable databases; see the Phase 2 PR checks for results.

First remote critical run: 161 passed, 1 failed (read-only ACL inventory did not yet recognize revision 0036). The audit now recognizes the exact revision with the same existing capability allowlist; no grants or test expectations were relaxed. Final-head validation is recorded in the PR checks.
