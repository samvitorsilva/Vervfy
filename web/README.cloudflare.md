# Cloudflare Workers deployment

Vervfy's frontend is a Next.js 16 App Router application. This deployment uses
the OpenNext Cloudflare adapter so server rendering, route handlers, cookies,
and the Next.js 16 `proxy.ts` continue to run on Workers.

## Local build and preview

Use Node.js 22, matching the existing Render frontend runtime.

Set the build-time variables in your shell (do not commit secrets):

```sh
export BACKEND_URL=https://vervfy.onrender.com
export SITE_URL=https://vervfy.com
export VERVFY_ENVIRONMENT=production
export NEXT_PUBLIC_POSTHOG_KEY="<copy the existing public PostHog project key>"
npm ci
npm run cf:build
npm run cf:preview
```

The preview runs in the local Workers runtime. Verify the public pages, locale
routing, login and registration, Google-auth redirects (where enabled), API
rewrites, PostHog consent/events, service worker, manifest, and generated
metadata before changing production DNS.

## Cloudflare Workers Builds

Create a new Worker connected to `samvitorsilva/Vervfy`:

- Worker name: `vervfy-web` (must match `web/wrangler.jsonc`)
- Root directory: `web`
- Production branch: `main`
- Build command: `npm ci && npm run cf:build`
- Deploy command:
  `npx --yes --package=@opennextjs/cloudflare@1.21.2 --package=wrangler@4.177.0 opennextjs-cloudflare deploy`
- Preview command: `npx --yes --package=wrangler@4.177.0 wrangler preview`

Configure these as build-time variables and make the non-secret runtime
variables available to the Worker:

- `BACKEND_URL=https://vervfy.onrender.com`
- `SITE_URL=https://vervfy.com`
- `VERVFY_ENVIRONMENT=production`
- `NEXT_PUBLIC_POSTHOG_KEY`: copy the existing value from the Vercel project;
  it is a public browser key, not a server secret.

Keep all backend credentials and OAuth secrets in the existing Render service.
Do not copy them into the frontend Worker.

## Production cutover

Do not attach `vervfy.com` until the Worker has a successful preview deployment
and the verification checklist above passes. First test the Worker on its
`workers.dev` URL. Then attach `vervfy.com` as a Workers custom domain in the
Cloudflare dashboard and verify HTTPS, cookies, auth callbacks, canonical URLs,
sitemap, robots.txt, and API proxying.

Keep the Vercel project and its domain configuration intact during the
transition so DNS can be rolled back quickly. Do not change Render, Supabase,
Backblaze B2, or the existing audio Worker as part of this frontend migration.

## Notes

- The Worker uses `nodejs_compat` because the app is Next.js 16 and its
  `src/proxy.ts` runs in the Node.js middleware runtime.
- OpenNext and Wrangler are invoked at pinned versions through `npx`, keeping
  the existing npm lockfile and Render's `npm ci` workflow unchanged.
- The initial migration does not configure a persistent Next.js incremental
  cache. Add one only if measured application behavior requires it.
