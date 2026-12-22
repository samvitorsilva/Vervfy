from collections import namedtuple
import json
from unittest.mock import MagicMock

import httpx
import pytest

from scripts import interactive_b2_migration as launcher


@pytest.mark.parametrize("failure", ["", "deployment", "partial", "postflight", "database"])
def test_rollout_recovers_and_preserves_allowlist(monkeypatch, tmp_path, capsys, failure):
    env = {launcher.AUDIO: "1", launcher.ACCOUNTS: "private-account",
           launcher.PAUSE: "1", launcher.ART: "0"}
    original = env.copy()
    revision = launcher.runner.B2_START_REVISION
    enabled = True
    deploys = upgrades = 0
    fail = [failure]
    secret = "secret-for-redaction"
    monkeypatch.setattr(launcher.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(launcher.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(launcher.getpass, "getpass", lambda prompt: secret)
    monkeypatch.setattr(launcher, "_environment", lambda: {})
    monkeypatch.setattr(launcher, "_ask", lambda prompt: "APPLY-0040")
    monkeypatch.setattr(launcher, "_verify_service_health_and_writer_pause", lambda: None)
    monkeypatch.setattr(launcher, "_run_read_only_preflight", lambda env: 0)
    for owner, name in [(launcher.runner, "validate_b2_migration_chain"),
                        (launcher.runner, "load_b2_target"), (launcher.core, "preflight"),
                        (launcher.runner, "_assert_writers_paused")]:
        monkeypatch.setattr(owner, name, MagicMock())
    engine = MagicMock()
    monkeypatch.setattr(launcher.core, "_engine", lambda target: engine)
    row = namedtuple("Policy", "enabled bucket region endpoint storage tenant daily monthly td tm")

    def sql(statement, args=None):
        nonlocal enabled
        result = MagicMock()
        if "version_num" in statement:
            result.scalar_one.return_value = revision
        if "FOR UPDATE" in statement:
            result.one.return_value = row(enabled, "vervfy-aiudio", "us-east-005",
                "https://s3.us-east-005.backblazeb2.com", 9000000000, 157286400,
                250000000, 1000000000, 100000000, 500000000)
        if "UPDATE vervfy" in statement:
            if fail[0] == "database":
                raise ValueError(secret)
            enabled = result.scalar_one.return_value = args[0]
        return result

    engine.begin.return_value.__enter__.return_value.exec_driver_sql.side_effect = sql

    def request(method, url, **kwargs):
        nonlocal deploys
        key = url.split("/")[-1]
        if "/env-vars/" in url:
            if method == "PUT":
                # The rollout must never clear or rewrite the saved allowlist.
                assert key != launcher.ACCOUNTS
                env[key] = kwargs["json"]["value"]
            return httpx.Response(200, json={"value": env[key]})
        if method == "POST":
            assert kwargs["json"] == {"commitId": "deployed"}
            if fail[0] == "partial" and deploys == 0:
                # Simulate env-var save succeeding before deployment creation fails.
                return httpx.Response(400)
            deploys += 1
            return httpx.Response(200, json={"id": "dep-abc"})
        if "limit=" in url:
            return httpx.Response(200, json=[{"deploy": {
                "status": "live", "commit": {"id": "deployed"}
            }}])
        failed = fail[0] == "deployment"
        return httpx.Response(200, json={"status": "build_failed" if failed else "live"})

    def upgrade(*args, **kwargs):
        nonlocal upgrades, revision
        assert not enabled
        assert env[launcher.AUDIO] == "0"
        assert env[launcher.ACCOUNTS] == original[launcher.ACCOUNTS]
        upgrades += 1
        if fail[0] != "postflight":
            revision = launcher.runner.B2_TARGET_REVISION
        return MagicMock(returncode=int(fail[0] == "postflight"))

    monkeypatch.setattr(launcher.httpx, "request", request)
    monkeypatch.setattr(launcher.subprocess, "run", upgrade)

    result = launcher.main(["--rollout"])
    assert result == int(bool(failure))
    state = tmp_path / ".vervfy-0040-recovery.json"

    if failure:
        saved = state.read_bytes()
        recovery = json.loads(saved)
        assert state.stat().st_mode & 0o777 == 0o600
        assert recovery["settings"] == original
        assert recovery["policy_enabled"] is True
        assert secret.encode() not in saved
        assert env[launcher.ACCOUNTS] == original[launcher.ACCOUNTS]
        assert env[launcher.AUDIO] == "0"

        # A subsequent invocation resumes from the recovery file, redeploys
        # the safe settings if needed, and completes without changing the list.
        fail[0] = ""
        assert launcher.main(["--rollout"]) == 0
        assert not state.exists()
        assert revision == launcher.runner.B2_TARGET_REVISION
        assert enabled is False
        assert env == {**original, launcher.AUDIO: "0"}
    else:
        assert enabled is False
        assert env == {**original, launcher.AUDIO: "0"}
        assert not state.exists()

    output = capsys.readouterr()
    assert secret not in output.out + output.err
    assert "private-account" not in output.out + output.err
