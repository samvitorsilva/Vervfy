"""Apply initplan-friendly scalar subqueries to tenant RLS settings.

Only rewrites current_setting() evaluation in existing policy expressions.
Policy names, roles, commands, predicates, and write checks remain unchanged.
"""

import re

import sqlalchemy as sa
from alembic import op

revision = "0068_rls_setting_initplans"
down_revision = "0067_auditable_account_cleanup_holds"
branch_labels = None
depends_on = None

MIGRATOR = "vervfy_prod_migrator"
DATABASE = "postgres"

# Exact production policy inventory reviewed on 2027-01-02. The storage.objects
# policy is Supabase-managed and intentionally excluded.
POLICIES = (
    ("public", "account_action_intents", "account_action_intents_tenant"),
    ("public", "account_recovery_codes", "account_recovery_codes_tenant"),
    ("public", "account_recovery_states", "account_recovery_states_tenant"),
    ("public", "account_verification_proofs", "account_verification_proofs_tenant"),
    ("public", "artist_photos", "artist_photos_tenant_isolation"),
    ("public", "auth_sessions", "auth_sessions_tenant_delete"),
    ("public", "auth_sessions", "auth_sessions_tenant_insert"),
    ("public", "auth_sessions", "auth_sessions_tenant_read"),
    ("public", "favorites", "favorites_tenant_isolation"),
    ("public", "playlist_tracks", "playlist_tracks_tenant_isolation"),
    ("public", "playlists", "playlists_tenant_isolation"),
    ("public", "provider_identities", "provider_identities_tenant_isolation"),
    ("public", "track_listens", "track_listens_tenant_isolation"),
    ("public", "tracks", "tracks_tenant_isolation"),
    ("public", "upload_jobs", "upload_jobs_tenant_isolation"),
    ("public", "users", "users_tenant_access"),
    ("public", "webauthn_credentials", "webauthn_credentials_tenant"),
    ("public", "webauthn_enrollments", "webauthn_enrollments_tenant"),
    ("public", "webauthn_handles", "webauthn_handles_tenant"),
    ("vervfy_storage", "objects", "storage_tenant_read"),
)

UPGRADE = (
    "ALTER POLICY account_action_intents_tenant ON public.account_action_intents "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY account_recovery_codes_tenant ON public.account_recovery_codes "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY account_recovery_states_tenant ON public.account_recovery_states "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY account_verification_proofs_tenant ON public.account_verification_proofs "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY artist_photos_tenant_isolation ON public.artist_photos "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY auth_sessions_tenant_delete ON public.auth_sessions "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true)) "
    "OR id::text = (SELECT current_setting('app.current_session_id', true)))",
    "ALTER POLICY auth_sessions_tenant_insert ON public.auth_sessions "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY auth_sessions_tenant_read ON public.auth_sessions "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true)) "
    "AND id::text = (SELECT current_setting('app.current_session_id', true)))",
    "ALTER POLICY favorites_tenant_isolation ON public.favorites "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY playlist_tracks_tenant_isolation ON public.playlist_tracks "
    "USING (EXISTS (SELECT 1 FROM public.playlists "
    "WHERE playlists.id::text = playlist_tracks.playlist_id::text "
    "AND playlists.user_id::text = (SELECT current_setting('app.current_user_id', true)))) "
    "WITH CHECK (EXISTS (SELECT 1 FROM public.playlists "
    "WHERE playlists.id::text = playlist_tracks.playlist_id::text "
    "AND playlists.user_id::text = (SELECT current_setting('app.current_user_id', true))))",
    "ALTER POLICY playlists_tenant_isolation ON public.playlists "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY provider_identities_tenant_isolation ON public.provider_identities "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY track_listens_tenant_isolation ON public.track_listens "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY tracks_tenant_isolation ON public.tracks "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY upload_jobs_tenant_isolation ON public.upload_jobs "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY users_tenant_access ON public.users "
    "USING (id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY webauthn_credentials_tenant ON public.webauthn_credentials "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY webauthn_enrollments_tenant ON public.webauthn_enrollments "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY webauthn_handles_tenant ON public.webauthn_handles "
    "USING (user_id::text = (SELECT current_setting('app.current_user_id', true))) "
    "WITH CHECK (user_id::text = (SELECT current_setting('app.current_user_id', true)))",
    "ALTER POLICY storage_tenant_read ON vervfy_storage.objects "
    "USING (tenant_id::text = (SELECT current_setting('app.current_user_id', true)))",
)

DOWNGRADE = (
    "ALTER POLICY account_action_intents_tenant ON public.account_action_intents "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY account_recovery_codes_tenant ON public.account_recovery_codes "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY account_recovery_states_tenant ON public.account_recovery_states "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY account_verification_proofs_tenant ON public.account_verification_proofs "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY artist_photos_tenant_isolation ON public.artist_photos "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY auth_sessions_tenant_delete ON public.auth_sessions "
    "USING (user_id::text = current_setting('app.current_user_id', true) "
    "OR id::text = current_setting('app.current_session_id', true))",
    "ALTER POLICY auth_sessions_tenant_insert ON public.auth_sessions "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY auth_sessions_tenant_read ON public.auth_sessions "
    "USING (user_id::text = current_setting('app.current_user_id', true) "
    "AND id::text = current_setting('app.current_session_id', true))",
    "ALTER POLICY favorites_tenant_isolation ON public.favorites "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY playlist_tracks_tenant_isolation ON public.playlist_tracks "
    "USING (EXISTS (SELECT 1 FROM public.playlists "
    "WHERE playlists.id::text = playlist_tracks.playlist_id::text "
    "AND playlists.user_id::text = current_setting('app.current_user_id', true))) "
    "WITH CHECK (EXISTS (SELECT 1 FROM public.playlists "
    "WHERE playlists.id::text = playlist_tracks.playlist_id::text "
    "AND playlists.user_id::text = current_setting('app.current_user_id', true)))",
    "ALTER POLICY playlists_tenant_isolation ON public.playlists "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY provider_identities_tenant_isolation ON public.provider_identities "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY track_listens_tenant_isolation ON public.track_listens "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY tracks_tenant_isolation ON public.tracks "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY upload_jobs_tenant_isolation ON public.upload_jobs "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY users_tenant_access ON public.users "
    "USING (id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY webauthn_credentials_tenant ON public.webauthn_credentials "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY webauthn_enrollments_tenant ON public.webauthn_enrollments "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY webauthn_handles_tenant ON public.webauthn_handles "
    "USING (user_id::text = current_setting('app.current_user_id', true)) "
    "WITH CHECK (user_id::text = current_setting('app.current_user_id', true))",
    "ALTER POLICY storage_tenant_read ON vervfy_storage.objects "
    "USING (tenant_id::text = current_setting('app.current_user_id', true))",
)


def _preflight(bind):
    identity = bind.execute(
        sa.text("SELECT session_user,current_user,current_database()")
    ).one()
    if tuple(identity) != (MIGRATOR, MIGRATOR, DATABASE):
        raise RuntimeError("0068 requires the direct production migrator login")
    revisions = bind.execute(
        sa.text("SELECT version_num FROM public.alembic_version")
    ).scalars().all()
    if revisions != ["0067_auditable_account_cleanup_holds"]:
        raise RuntimeError("0068 requires the exact 0067 Alembic revision")

    rows = bind.execute(sa.text("""
        SELECT schemaname,tablename,policyname,qual,with_check
          FROM pg_catalog.pg_policies
         WHERE (schemaname,tablename,policyname) IN (
             SELECT * FROM unnest(
                 CAST(:schemas AS text[]),
                 CAST(:tables AS text[]),
                 CAST(:policies AS text[])
             )
         )
         ORDER BY schemaname,tablename,policyname
    """), {
        "schemas": [item[0] for item in POLICIES],
        "tables": [item[1] for item in POLICIES],
        "policies": [item[2] for item in POLICIES],
    }).all()
    if len(rows) != len(POLICIES):
        raise RuntimeError(
            f"0068 expected exactly {len(POLICIES)} reviewed policies; found {len(rows)}"
        )
    def compact(value):
        return re.sub(r"\\s+", "", value or "")

    user_expr = "current_setting('app.current_user_id'::text, true)"
    simple = "((user_id)::text = " + user_expr + ")"
    expected = {
        (schema, table, policy): (simple, simple)
        for schema, table, policy in POLICIES
        if table not in ("auth_sessions", "users", "playlist_tracks", "objects")
    }
    expected[("public", "users", "users_tenant_access")] = (
        "((id)::text = " + user_expr + ")",
        "((id)::text = " + user_expr + ")",
    )
    session_user = "current_setting('app.current_user_id'::text, true)"
    session_id = "current_setting('app.current_session_id'::text, true)"
    expected[("public", "auth_sessions", "auth_sessions_tenant_delete")] = (
        "(((user_id)::text = " + session_user + ") OR ((id)::text = " + session_id + "))",
        None,
    )
    expected[("public", "auth_sessions", "auth_sessions_tenant_insert")] = (
        None,
        "((user_id)::text = " + session_user + ")",
    )
    expected[("public", "auth_sessions", "auth_sessions_tenant_read")] = (
        "(((user_id)::text = " + session_user + ") AND ((id)::text = " + session_id + "))",
        None,
    )
    playlist_expr = (
        "(EXISTS ( SELECT 1\\n   FROM playlists\\n  WHERE "
        "(((playlists.id)::text = (playlist_tracks.playlist_id)::text) AND "
        "((playlists.user_id)::text = " + user_expr + "))))"
    )
    expected[("public", "playlist_tracks", "playlist_tracks_tenant_isolation")] = (
        playlist_expr,
        playlist_expr,
    )
    expected[("vervfy_storage", "objects", "storage_tenant_read")] = (
        "((tenant_id)::text = " + user_expr + ")",
        None,
    )
    for row in rows:
        key = (row.schemaname, row.tablename, row.policyname)
        if key not in expected or tuple(map(compact, (row.qual, row.with_check))) != tuple(
            map(compact, expected[key])
        ):
            raise RuntimeError(
                f"0068 policy differs from its reviewed definition: "
                f"{row.schemaname}.{row.tablename}.{row.policyname}"
            )
    owner_mismatch = bind.execute(sa.text("""
        SELECT n.nspname,c.relname,pg_catalog.pg_get_userbyid(c.relowner)
          FROM pg_catalog.pg_class c
          JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
         WHERE (n.nspname,c.relname) IN (
             SELECT * FROM unnest(CAST(:schemas AS text[]),CAST(:tables AS text[]))
         )
           AND NOT pg_catalog.pg_has_role(current_user,c.relowner,'SET')
    """), {
        "schemas": [item[0] for item in POLICIES],
        "tables": [item[1] for item in POLICIES],
    }).first()
    if owner_mismatch:
        raise RuntimeError(
            f"0068 migration login cannot SET ROLE to policy table owner: "
            f"{tuple(owner_mismatch)!r}"
        )


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0068 requires PostgreSQL")
    _preflight(bind)
    for statement in UPGRADE:
        op.execute(statement)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("0068 requires PostgreSQL")
    for statement in DOWNGRADE:
        op.execute(statement)
