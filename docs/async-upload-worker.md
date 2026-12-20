# Asynchronous upload queue

Asynchronous uploads are disabled in `render.yaml`. The API therefore keeps
using its synchronous upload path. The standalone worker remains available for
a separately approved runtime, but it is not embedded in the API or provisioned
by the free-tier Render Blueprint.

## Queue and recovery model

PostgreSQL is the source of truth. The API stages the uploaded object and
creates/retrieves upload jobs through tenant-scoped `SECURITY DEFINER`
functions; it has no direct table privileges on `public.upload_jobs`.
`storage_cleanup_worker` claims pending jobs through PostgreSQL routines using
`FOR UPDATE SKIP LOCKED`; expiring, token-fenced database leases allow another
worker to recover work after a crash. Every worker read or state transition on
`upload_jobs` also uses a lease-fenced routine, never direct ORM or table SQL.
Retry deadlines are persisted in PostgreSQL and use bounded exponential
backoff with jitter; attempt limits remain enforced by the claim routine.
Track and storage work continues through tenant-scoped sessions.

Redis is optional and is used only for wake-up hints. If it is absent or loses
data, the worker polls PostgreSQL and still discovers pending or expired jobs.
Redis availability, persistence, queue history, and heartbeat state are not
required for accepting or recovering a committed upload. A Redis hint failure
after commit is logged and does not change the durable job state.

The worker remains a separate process (`python scripts/upload_worker.py`).
Do not run it inside the API process: a separate worker avoids competing API
and worker lifecycles, resource contention, and shutdown/lease ambiguity. No
in-process safety case has been established.

## Runtime requirements before enablement

The worker needs:

- `VERVFY_UPLOAD_WORKER_ENABLED=1` and `VERVFY_ASYNC_UPLOADS=1`.
- `VERVFY_UPLOAD_QUEUE_DURABLE=1` and
  `VERVFY_UPLOAD_QUEUE_RECOVERY_READY=1` only after migration and recovery
  checks are complete.
- `DATABASE_URL` for tenant-scoped processing.
- `VERVFY_UPLOAD_WORKER_DATABASE_URL` using the dedicated
  `storage_cleanup_worker` login on the same PostgreSQL database for global
  claim, lease-renewal, and release routines. This role has no direct
  `upload_jobs` table access. Do not give this credential to the API.
- The staged-object storage credentials used by the API.

`REDIS_URL` is optional. No upload-queue-specific Redis URL or persistence
configuration is required.

Before any separately approved enablement, set
`VERVFY_STORAGE_WRITES_PAUSED=1` on every API and worker instance, stop and
drain writers/workers, then apply the forward-only Alembic migrations using
the reviewed production migration process. Keep writes paused until
postflight, role grants, tenant isolation, job claims, lease expiry and
renewal, retry scheduling and exhaustion, Redis loss, PostgreSQL polling, and
recovery after worker restart are verified in an isolated environment. Never
use a production application or worker credential to run migrations.

Supabase uploads use create-only writes, bounded retries, and exact size/digest
verification. An abandoned managed allocation may be reused only for the same
tenant, kind, extension, size, and digest after its reconciliation lease and
age threshold expire. Mismatched objects are quarantined and retained; no
automated path physically deletes provider objects or refunds retained quota.
Objects without a persisted expected digest remain held for manual
reconciliation.

Keep all async flags disabled until that evidence and a separate deployment
approval exist.

The Render Blueprint declares no paid queue Redis or background worker. This
change does not provision services, deploy code, or alter production data. The
free-tier API continues to use synchronous uploads; enabling asynchronous
uploads requires an independently operated worker runtime and remains outside
the current configuration.
