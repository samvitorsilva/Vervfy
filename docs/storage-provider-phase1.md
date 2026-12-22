# Storage provider foundation (Phase 1)

Supabase remains the default and only registered deployed provider. B2 and
Tigris are rejected; no credentials, SDKs, bucket creation, routing switches or
migration of physical objects are introduced. The existing guarded filesystem
adapter remains available solely for disposable local tests.

`storage_providers.StorageProvider` defines verified create-only upload and
bounded download operations. The Supabase implementation reuses the existing
network deadlines, checksum verification, cache policy and create-only request.
Managed lifecycle dispatch uses an immutable `ProviderId` carried by the frozen
namespace binding. Existing signing, playback, offline, auth and UI entry points
continue to use their reviewed behavior. The interface exposes no delete method.

Alembic revision `0035_storage_providers` is additive and forward-only. Existing
namespace and object rows acquire the constant `supabase` provider identity.
Namespace UUIDs, endpoints, buckets, paths, reservations, tenant IDs and cleanup
obligations remain unchanged. The namespace immutability trigger remains in
place; an object trigger also prevents provider reassignment. A composite foreign
key binds each object to its namespace's provider. This phase deliberately keeps
the existing single namespace; it does not support provisioning another provider.

A restricted `provider_quota_policy` row initializes the Supabase ceiling from
the existing installation ceiling. Only the migration administrator can configure
it; runtime roles cannot read or modify the policy. FORCE RLS and an explicit
capability-owner policy protect it. Admission locks the provider policy before
the existing global/tenant policy, requires READ COMMITTED and counts all retained
reservations in every state. Unknown inventory blocks uploads. Caller limits can
only lower the existing tenant ceiling. Failed/ambiguous uploads remain charged;
there are no refunds. Rolled-back transactions create no committed reservation.
Old `reserve_sized_object` callers transparently receive both provider and existing
quota checks. The original global helper is private to the capability owner.

Apply only through the repository's reviewed migration process after isolated
validation. There is no startup bootstrap, production runner target change or
production action in this implementation. Older production/inventory writers
pinned to database revision 0034 intentionally fail closed at 0035 and require separately
reviewed upgrades before use. The read-only ACL audit recognizes the exact 0035
capability allowlist. The older runner recognizes the exact additive source
revision while retaining its explicit 0034 migration target and database gates.
Physical cleanup, worker claim revocations and namespace
`physical_cleanup_enabled=false` constraints remain unchanged.

Validation includes provider dispatch, disabled providers, immutable bindings,
0034-to-0035 row preservation, cross-tenant concurrent admissions, provider/tenant/
global ceiling enforcement, unknown inventory, rollback, failed-upload retention,
runtime ACL/RLS and disabled cleanup. PostgreSQL tests create fresh Unix-socket
clusters with synthetic accounts only. No hosted database or Storage access is
required.
