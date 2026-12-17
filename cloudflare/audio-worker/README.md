# Private B2 audio Worker

This Worker is an optional, same-origin streaming path for Vervfy playback. It does
not make the bucket public and does not expose B2 URLs or credentials to browsers.

## Request flow

1. The browser requests `/_audio/{object_uuid}` with its normal HttpOnly
   `auralis_session` cookie, signed lease query, and optional Range header.
2. The Worker forwards the cookie and capability to the fixed Render API
   `/api/b2/objects/{uuid}/worker-admission` endpoint.
3. The API authenticates the current session, verifies account ownership and the
   signed lease, caps the range, and validates the request before any B2 read.
4. Only after admission succeeds, the Worker performs a version-pinned,
   bucket-fixed, SigV4 S3 GET against Backblaze and streams the response.

Every range request obtains a fresh admission. No approval is reusable as a bearer
token. This Cloudflare path does not consume Vervfy's direct-egress ledger because
Backblaze identifies Cloudflare as a Bandwidth Alliance partner with unlimited free
egress. The Worker accepts no client-supplied upstream URL, bucket, object key, or
version ID.

## Configure

The checked-in `wrangler.toml` intentionally has no production route. It only
configures the Worker name, entry point, and fixed API origin.

Set these Worker secrets in Cloudflare:

- `B2_KEY_ID`: the bucket-restricted Backblaze application key ID.
- `B2_APPLICATION_KEY`: the matching application key secret.

The Backblaze key must be restricted to bucket `vervfy-aiudio` with read-file
permission. Never paste either secret into GitHub, chat, or a browser-visible
variable. Do not use a master key.

Before enabling playback, verify that the Render API is reachable at
`https://vervfy-api.onrender.com`, the B2 key is bucket-scoped and can read
existing versions, and the API has the same active database and signing secret
as the existing B2 lease path.

## Activation gates

All repository-side switches are off by default:

- Render `VERVFY_B2_ENABLED=0` (existing B2 adapter switch).
- Render `VERVFY_B2_CLOUDFLARE_WORKER_ENABLED=0` (lease URLs remain on the
  existing API content route).
- Cloudflare has no checked-in `vervfy.com/_audio/*` route.

Do not enable the Worker lease switch until the Worker is deployed and its
private B2 read path is verified. Then attach the route and enable the backend
switch as a coordinated change. Keep the existing `/api/b2/.../content` route
available as a rollback path.

## Important limitation

The Worker validates the exact object version, HTTP status, byte count, and
Content-Range before streaming. It intentionally does not buffer the complete
audio object to recompute the stored SHA-256 digest. The API admission response
is private and no-store; the Worker response is also private and no-store.
