# Private B2 audio Worker

This Worker is an optional delivery path for existing private B2 audio objects. It does not change storage ownership, upload behavior, Supabase routing, or the existing Render-served B2 content endpoint.

## Request flow

1. The browser requests the existing same-origin /api/b2/objects/{uuid}/content playback URL. Its HttpOnly auralis_session cookie and optional Range header accompany the request.
2. Cloudflare routes only that content path to this Worker.
3. The Worker forwards the session cookie, signed playback query parameters, and requested range to the fixed Render API origin.
4. Render authenticates the current account/session, verifies the existing B2 signature and session proof, checks object ownership, and validates the range. This Worker route does not consume the direct-egress application ledger because B2-to-Cloudflare transfer is covered by the Bandwidth Alliance.
5. Only after admission succeeds does the Worker make a version-pinned, signed GET to the fixed private B2 bucket. The Worker streams the response and checks the provider status, version ID, length, and range metadata.

The Worker never accepts a caller-provided upstream host, bucket, or object key. It never returns a B2 URL. It does not store or cache audio.

## Worker secrets

Configure these as Cloudflare Worker secrets (never commit their values):

- B2_KEY_ID: the B2 application key ID.
- B2_APPLICATION_KEY: the matching B2 application key.

The B2 application key must be restricted to the vervfy-aiudio bucket and have only the read permissions required for S3 object retrieval. Do not use a master key or a key with write/delete/list permissions. Confirm the actual key capabilities in Backblaze before enabling the route.

The Worker uses the fixed API origin https://vervfy.onrender.com and fixed S3 endpoint https://s3.us-east-005.backblazeb2.com.

## Cloudflare route

After the Worker has been independently tested and its secrets are confirmed, attach this route to the Worker:

    vervfy.com/api/b2/objects/*/content

Do not attach a catch-all route. Do not change DNS records for this integration. If the site serves playback from another hostname, configure and verify that hostname separately before routing it.

## Deployment safety

Do not deploy this Worker or attach the route until all of the following are verified:

- The backend admission endpoint and regression tests pass in CI.
- A private B2 test object can be fetched with a version-pinned range request.
- The deployed Render API accepts the forwarded auralis_session cookie and rejects expired, revoked, cross-account, and modified playback capabilities.
- Expired, revoked, cross-account, and modified playback capabilities are rejected before any B2 GET.
- The Worker fetches only through Cloudflare, so Backblaze's partner-network egress exemption applies; do not route the same media fetch directly through Render.
- B2 returns the expected x-amz-version-id, HTTP status, Content-Length, and, for ranges, Content-Range.
- The B2 key is bucket-restricted and read-only.

The existing /api/b2/objects/{uuid}/content backend route remains available as a rollback path when the Cloudflare route is removed. This integration bypasses only the direct-egress ledger for the Cloudflare-served playback path. The existing Render-served content route retains its original ledger enforcement. Backblaze's published pricing identifies unlimited free egress through Cloudflare and its private-bucket guide explicitly documents Cloudflare Workers for private B2 content; verify the account's current terms before activation.