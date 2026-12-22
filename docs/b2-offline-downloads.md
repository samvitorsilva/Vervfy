# B2 offline downloads

B2-backed offline downloads use the same private Cloudflare audio Worker as
streaming, but they have a separate signed purpose.

1. The authenticated application issues a short-lived `purpose=offline` lease
   only when `VERVFY_B2_OFFLINE_ENABLED=1`.
2. The Worker forwards the signed lease and current session cookie to the
   Render admission endpoint. The API rechecks the account, session proof,
   lease signature, and account-owned object mapping.
3. Offline admission rejects all Range requests and returns metadata for the
   complete, version-pinned object. It does not use the playback range limit.
4. The Worker fetches the exact B2 object version, checks its version ID and
   complete content length, and returns the trusted SHA-256 digest in
   `X-Content-SHA256`.
5. The browser hashes the downloaded bytes and compares the digest both with
   the Worker header and the track's content-addressed ID before writing the
   audio to IndexedDB.

Playback leases remain range-capable and keep their existing bounded-range
behavior. Offline admission is not a general-purpose content endpoint: it
requires the authenticated session, an offline-specific signature, the global
offline feature flag, and a full-object request.

Deploy the Render API and the `workers/b2-audio` Cloudflare Worker together.
Keep `VERVFY_B2_OFFLINE_ENABLED=1` only when offline downloads are intended
to be available. The Worker deployment is separate from the Next.js/Vercel
deployment.
