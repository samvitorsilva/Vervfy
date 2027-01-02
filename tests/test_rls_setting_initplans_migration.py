"""Contract tests for the narrowly scoped RLS setting initplan migration."""

import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa


ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "alembic/versions/0068_rls_setting_initplans.py"


def load_migration():
    spec = importlib.util.spec_from_file_location("rls_initplan_migration", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_targets_exact_reviewed_policy_inventory():
    migration = load_migration()
    assert len(migration.POLICIES) == 20
    assert len(set(migration.POLICIES)) == 20
    assert len(migration.UPGRADE) == 20
    assert len(migration.DOWNGRADE) == 20
    assert ("storage", "objects", "storage_cleanup_identity_restrict_all") not in (
        migration.POLICIES
    )


def test_upgrade_and_downgrade_preserve_policy_commands_and_roles():
    migration = load_migration()
    for statement in migration.UPGRADE + migration.DOWNGRADE:
        normalized = statement.upper()
        assert normalized.startswith("ALTER POLICY ")
        assert " TO " not in normalized
        assert " FOR " not in normalized
        assert " ENABLE ROW LEVEL SECURITY" not in normalized
        assert " DISABLE ROW LEVEL SECURITY" not in normalized
    assert all(
        "(SELECT CURRENT_SETTING(" in statement.upper()
        for statement in migration.UPGRADE
    )
    assert all(
        "(SELECT CURRENT_SETTING(" not in statement.upper()
        for statement in migration.DOWNGRADE
    )


def test_upgrade_keeps_missing_setting_semantics():
    migration = load_migration()
    for statement in migration.UPGRADE:
        if "current_setting" in statement:
            assert "current_setting('app.current_user_id', true)" in statement
    session_delete = next(
        statement for statement in migration.UPGRADE
        if "auth_sessions_tenant_delete" in statement
    )
    session_read = next(
        statement for statement in migration.UPGRADE
        if "auth_sessions_tenant_read" in statement
    )
    assert "app.current_session_id', true" in session_delete
    assert "app.current_session_id', true" in session_read
    playlist_tracks = next(
        statement for statement in migration.UPGRADE
        if "playlist_tracks_tenant_isolation" in statement
    )
    assert "EXISTS (SELECT 1 FROM public.playlists" in playlist_tracks
    assert "WITH CHECK" in playlist_tracks


def test_preflight_rejects_wrong_database_identity_before_catalog_access():
    migration = load_migration()
    bind = Mock()
    bind.execute.return_value.one.return_value = (
        "some_other_login", "some_other_login", "postgres"
    )
    with pytest.raises(RuntimeError, match="direct production migrator"):
        migration._preflight(bind)
    assert bind.execute.call_count == 1


def test_preflight_rejects_incomplete_policy_inventory():
    migration = load_migration()
    bind = Mock()
    identity = Mock()
    identity.one.return_value = (
        "vervfy_prod_migrator", "vervfy_prod_migrator", "postgres"
    )
    revisions = Mock()
    revisions.scalars.return_value.all.return_value = [
        "0067_auditable_account_cleanup_holds"
    ]
    inventory = Mock()
    inventory.all.return_value = []
    bind.execute.side_effect = [identity, revisions, inventory]
    with pytest.raises(RuntimeError, match="expected exactly 20"):
        migration._preflight(bind)
    assert bind.execute.call_count == 3
