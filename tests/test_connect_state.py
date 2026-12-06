from unittest.mock import Mock
import json

import pytest

from connect_security import ConnectIdentity
from connect_state import ConnectState
from playback_connect import PlaybackState


def test_update_passes_account_scoped_keys():
    client = Mock()
    client.eval.return_value = 1
    state = PlaybackState("device", "track", 12.5, True, 1)
    assert ConnectState(client).update(ConnectIdentity("account", "session", 1), state, 0)
    args = client.eval.call_args.args
    assert args[1] == 6
    assert len({key.split("{")[1].split("}")[0] for key in args[2:8]}) == 1
    assert json.loads(args[12])["revision"] == 1


@pytest.mark.parametrize("revision", [-1, True, 1, 2**53 - 1])
def test_reject_wrong_revision(revision):
    client = Mock()
    with pytest.raises(ValueError):
        ConnectState(client).update(
            ConnectIdentity("account", "session", 1),
            PlaybackState("device", "track", 0, False, 1), revision,
        )
    client.eval.assert_not_called()


def test_read_snapshot():
    client = Mock()
    client.get.return_value = b'{"device_id":"device","track_id":"track","position_seconds":0,"playing":false,"revision":1}'
    assert ConnectState(client).read("account").revision == 1


def test_missing_snapshot():
    client = Mock()
    client.get.return_value = None
    assert ConnectState(client).read("account") is None
