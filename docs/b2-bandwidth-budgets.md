# B2 transfer budgets

## Budget model

Backblaze B2 includes the first 10 GB of stored data and monthly egress up to
three times average stored data. Egress above that allowance is currently
$0.01/GB for direct transfers. B2 calculates average storage from byte-hours,
so a live byte count is not an exact substitute for the billed monthly average.
See [B2 pricing](https://www.backblaze.com/cloud-storage/pricing).

Vervfy's admission limits use retained object bytes as the available measured
quantity. The shared monthly pool is capped at 3× current retained B2 bytes,
up to 27 GB. Current bytes can exceed the actual byte-hour average, so the
ratio is an allocation target, while the hard cap bounds the possible fee:

| Scope | Retained storage limit | Playback allowance | Maximum transfer ceiling |
| --- | ---: | ---: | ---: |
| Account | 1 GiB (1,073,741,824 bytes) | 3× account B2 bytes, up to 3 GiB/month | shared globally |
| Vervfy B2 bucket | 9,000,000,000 bytes (about 8.38 GiB) | 3× current retained B2 bytes, up to 27 GB/month | 27 GB/month and 3 GB/day |

The 9 GB bucket ceiling is below B2's 10 GB storage free tier. At that ceiling,
the 27 GB maximum egress cap bounds direct-egress overage to at most about
$0.27/month at the published rate, even when new objects arrive late in the
month. The daily ceiling limits bursts; the shared monthly ceiling is the cost
guard. Every admission uses the same locked global ledger and adds both
verification and playback bytes to the shared totals.

Verification has a separate per-account budget of 1 GiB/day and 1 GiB/month,
matching the account storage ceiling. Playback divides the shared pool with
each account receiving 50% as an equal share and 50% in proportion to its
retained B2 bytes. For example, if account B has 40% of retained bytes and two
accounts are active, B's playback budget is 45% of the pool (25% equal share,
20% storage share). All account playback entitlements sum to the global pool;
verification also consumes that pool. Retained held attempts count because
their bytes remain billable storage.

Current retained bytes can exceed the true monthly byte-hour average when new
objects arrive late in a billing cycle. The 3× value is therefore not a
guarantee of zero cost. The fixed 27 GB global cap bounds the possible
direct-egress charge even in that case. This estimate assumes Vervfy is the
only workload consuming the B2 account's free-egress allowance; unrelated B2
transfers can reduce the available allowance.

## Upload integrity

Upload verification remains a full version-pinned readback followed by a
SHA-256 comparison against the digest captured before upload. The existing
S3-compatible upload sends that digest as user metadata; metadata only repeats
the caller's claim, and the returned version ID confirms object identity, not
content. A partial read or an ETag comparison would not prove the entire
object's SHA-256. The B2 S3 [`PutObject` documentation](https://www.backblaze.com/apidocs/s3-put-object)
does not specify a server SHA-256 checksum contract that can replace this
readback. Skipping it would weaken the current integrity guarantee, so
verification bytes have their own budget and still count against the global
limit.

## Transfer reuse and artwork

The adapter caches complete, checksum-verified playback objects and exact
playback ranges in a bounded 64 MiB in-process LRU keyed by account, object ID,
immutable B2 version, and range. A range is cached only after B2 confirms its
version, status, range, and length; it does not claim a full-object SHA-256
check. Repeated full or identical range requests avoid another B2 GET and
egress charge. Offline downloads still require a complete checksum-verified
response; browser offline copies are unchanged. Logout, logout-all, and account
deletion clear that account's local entries and fence in-flight reads from
repopulating them. Cache state is process-local and disappears on restart.

Uploads already extract and normalize embedded art while parsing the audio
file. B2 audio uploads now retain that cover in the existing track record
instead of clearing it when audio moves to B2. The local B2 migration also
extracts embedded art from its validated source file and fills only a missing
cover field using the captured media-version fence. User covers and managed
cover paths are preserved. No audio or artwork objects are deleted or replaced.
