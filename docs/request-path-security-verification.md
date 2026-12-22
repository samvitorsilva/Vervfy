# Request-path security verification — 2026-12-05

## Manual verification — user-reported

- The user reports that songs play and account deletion completes in the local
  browser. The reviewer could not independently observe that browser session.
- A reviewer-run local API check used a temporary SQLite account and synthetic
  WAV: upload returned HTTP 200, the expected legacy playback-lease fallback
  returned HTTP 409, and an authenticated Range request returned HTTP 206 with
  `audio/x-wav` and a valid RIFF signature. This confirms stream transport, not
  audible playback or the account-deletion interface.

## Automated verification

- Python: **589 passed, 126 subtests passed** (566 combined + 23 supplemental).
  Includes SQL payload tests, two-account route tests, disposable PostgreSQL RLS,
  passkeys, OAuth, storage ACLs, B2, artwork, album, streaming, quota and manifest
  boundaries. No skipped tests in these final runs.
- Chromium against the local production build: **13 passed, 2 failed**
  (14-test run plus one supplemental test). Passing checks cover real HTTP
  two-account isolation, cross-account UI data, lease renewal, Supabase and B2
  offline playback, logout races, OAuth controls, private artwork caching/editing,
  nonce CSP and service-worker offline fallback.
- Remaining failure: the broad 60-upload smoke flow cannot fetch a synthetic
  signed media hostname after a stream redirect (`ERR_NAME_NOT_RESOLVED`).
  The standalone lease and offline flows pass. This failure remains unresolved;
  do not call the entire browser suite green. Earlier HTTP fixture CSP failures
  were fixed by using synthetic HTTPS media, without weakening production CSP.
- Supplemental account-deletion browser check timed out before reaching account
  settings (`Open account` button unavailable). Its cache-isolation assertions
  were therefore not reached. Backend account isolation passed; automated
  frontend deletion cache isolation remains unverified. See the separate
  user-reported manual result above.
- Python `pip check`: no broken requirements. Frontend `npm ls --omit=dev
  --depth=0`: clean. Next.js production webpack build and TypeScript passed.
  Turbopack failed on this environment's subprocess port-binding restriction.
  This is compatibility validation, not a new vulnerability-feed audit.

Raw final logs are in `reports/security-request-path/`.

## TestClient hang

With identical request tests, the sandbox waits indefinitely at AnyIO's
cross-thread portal (`start_task_soon` / `run_sync_from_thread`), while the
approved outside-sandbox run completes: 3 tests + 12 subtests in 1.97 seconds.
The local environment initially had Starlette 1.10.0 / AnyIO 4.13.0 despite the
working tree pinning Starlette 1.3.1 / AnyIO 4.14.2. Installed those existing pins;
`pip check` passes. Pins alone do not cure the sandbox restriction. No application
middleware was bypassed and TestClient was not replaced with direct function calls.

Reproduce in an environment permitting the event loop's cross-thread wakeups:

```sh
env -i PATH=/usr/bin:/bin HOME=/tmp DATABASE_URL=sqlite:///:memory: \
  VERVFY_SECRET_KEY=isolated-security-test REDIS_URL= \
  VERVFY_ENVIRONMENT=development timeout 90 .venv/bin/python -m pytest -q \
  tests/test_sql_idor_isolation.py -o faulthandler_timeout=15
```

Do not retry indefinitely in a restricted sandbox; the timeout and traceback
make the infrastructure limitation explicit.

## Changes and scope

Database log records now redact configured database URLs, encoded/decoded
passwords, PostgreSQL URLs and libpq password fields, including tracebacks.
Invalid URL/engine setup emits generic errors with suppressed exception chains.
SQLAlchemy hides bound parameters; unhandled database request exceptions return
an explicit generic 503. Five sentinel-based credential regressions pass.
This does not scrub historical logs or arbitrary external tooling/SQL logging.

Corrected stale fixtures: migration-head assertion, retired artwork flag,
optional passkey modules, ACL setup ordering, legacy Supabase trial isolation
from B2 defaults, and synthetic SQLite storage. These changes do not enable
optional features or alter storage rollout/deletion policy. Existing user edits
to requirements, CSP enforcement and artwork expiry were preserved.

Frontend documents use nonce/strict-dynamic scripts, inline style support,
Supabase media/connect sources, self/blob workers and media. API CSP does not
substitute for document CSP. OAuth controls and backend tests were verified with
synthetic providers; no real Google consent flow or production signed URL was
used.

## Production and rotation status

Render deployed commit `581f910` and reports it live. Production `/healthz` and
`/api/csrf` returned HTTP 200. The API response now includes an enforced
`Content-Security-Policy` with the expected self, Supabase media, and object
restrictions; it no longer sends the report-only policy. Unauthenticated
`/api/me`, upload, and stream requests each returned HTTP 401. These checks
confirm the auth gate; successful production login, upload, and playback were
not verified because no isolated production test account was available. No
production data was written by these checks.

Credential exposure is **unconfirmed**. Searches of repository source/history,
local reports, and the local Vervfy log found no real database URL with
credentials; matches were test/example values. The Render log search failed, so
historical production logs could not be checked. The user directed that
precautionary rotation be deferred. No credentials were rotated and no
production secret values were read or changed.

No persistent/shared or production database migrations were applied. PostgreSQL
tests create and migrate disposable local test clusters as fixtures, then clean
them up. Physical provider deletion remains disabled. See
`credential-rotation-procedure.md` for the value-free rotation steps if later
resumed.
