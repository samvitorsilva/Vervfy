"""Shared account-row deletion transaction used by self-service and admin CLI."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select

import storage_lifecycle
from db import (
    ArtistPhoto,
    Favorite,
    Playlist,
    PlaylistTrack,
    ProviderIdentity,
    TrackListen,
    TrackRecord,
    UploadJob,
    User,
    tenant_session,
)


def delete_account_records(
    user_id: str,
    *,
    session_factory=tenant_session,
    lifecycle=storage_lifecycle,
) -> None:
    """Delete account-owned rows and let database triggers queue storage cleanup."""
    with session_factory(user_id) as session:
        lifecycle.bound_transaction(session)
        owner_id = session.scalar(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        if owner_id is None:
            raise HTTPException(status_code=404, detail="Account not found")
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
        session.query(UploadJob).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(Playlist).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(ProviderIdentity).filter_by(user_id=user_id).delete(
            synchronize_session=False
        )
        session.query(User).filter_by(id=user_id).delete(synchronize_session=False)
        session.commit()
