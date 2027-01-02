"""Shared account-row deletion transaction used by self-service and admin CLI."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select, text

import storage_lifecycle
from db import (
    ArtistPhoto,
    Favorite,
    Playlist,
    PlaylistTrack,
    ProviderIdentity,
    TrackListen,
    TrackRecord,
    User,
    tenant_session,
)

OWNER_A_ACCOUNT_ID = "9db0e131461940ec9d3fc22654e13346"


def ensure_account_deletion_allowed(user_id: str) -> None:
    if user_id == OWNER_A_ACCOUNT_ID:
        raise HTTPException(
            status_code=403,
            detail="This account is protected from deletion",
        )


def delete_account_records(
    user_id: str,
    *,
    session_factory=tenant_session,
    lifecycle=storage_lifecycle,
) -> None:
    """Delete account-owned rows and let database triggers queue storage cleanup."""
    ensure_account_deletion_allowed(user_id)
    with session_factory(user_id) as session:
        lifecycle.bound_transaction(session)
        owner_id = session.scalar(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        if owner_id is None:
            raise HTTPException(status_code=404, detail="Account not found")
        if session.bind.dialect.name == "postgresql":
            # recording_claims has no FK to users. Its tenant-bound SECURITY
            # DEFINER procedure removes titles, artists, durations and hashes;
            # the B2 trigger below separately snapshots immutable object IDs.
            # Queue every tenant-owned Supabase object, including reservations
            # and unreferenced uploads that reference-delete triggers cannot see.
            session.execute(
                text(
                    "SELECT vervfy_storage.queue_account_storage_cleanup(:owner)"
                ),
                {"owner": user_id},
            )
            session.execute(
                text(
                    "SELECT vervfy_storage.delete_account_recording_claims(:owner)"
                ),
                {"owner": user_id},
            )
        # Database triggers queue cleanup in the same transaction.
        # Never physically delete storage objects before commit.
        playlist_ids = select(Playlist.id).where(Playlist.user_id == user_id)
        session.query(PlaylistTrack).filter(
            PlaylistTrack.playlist_id.in_(playlist_ids)
        ).delete(synchronize_session=False)
        session.query(Favorite).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(TrackListen).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(ArtistPhoto).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(TrackRecord).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        # upload_jobs.user_id has an ON DELETE CASCADE foreign key. Let
        # PostgreSQL remove those child rows when User is deleted: app_runtime
        # intentionally has no direct upload_jobs DELETE privilege, and the
        # existing upload_jobs trigger still enforces its maintenance gate.
        session.query(Playlist).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(ProviderIdentity).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(User).filter_by(id=user_id).delete(synchronize_session=False)
        session.commit()
