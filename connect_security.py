"""Security helpers for the future Connect gateway."""
from dataclasses import dataclass
from collections.abc import Mapping


@dataclass(frozen=True)
class ConnectIdentity:
    account_id: str
    session_id: str
    session_version: int


def validate_identity(session, user_store, session_store):
    """Validate a server-decoded session; never accept client-supplied identity."""
    if not isinstance(session, Mapping):
        return None
    account = session.get("user_id")
    sid = session.get("sid")
    version = session.get("sv")
    if not isinstance(account, str) or not account:
        return None
    if not isinstance(sid, str) or not sid or type(version) is not int:
        return None
    user = user_store.get_by_id(account)
    if user is None or user["session_version"] != version:
        return None
    if not session_store.is_valid(sid, account):
        return None
    return ConnectIdentity(account, sid, version)


def origin_allowed(origin, allowed_origins):
    """Exact allowlist; missing, null and wildcard origins are rejected."""
    return (
        isinstance(origin, str)
        and origin not in ("", "null", "*")
        and origin in allowed_origins
    )
