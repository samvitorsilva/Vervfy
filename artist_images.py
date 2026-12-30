"""Shared TheAudioDB artist and track artwork lookups with paced background resolution."""
from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from sqlalchemy import text

from db import ArtistImage, SessionLocal, TrackCoverCache

log = logging.getLogger("vervfy.artist_images")

AUDIODB_BASE_URL = "https://www.theaudiodb.com/api/v1/json"
AUDIODB_DEFAULT_API_KEY = "123"
AUDIODB_FRESH_SECONDS = 180 * 24 * 60 * 60
AUDIODB_NOT_FOUND_SECONDS = 30 * 24 * 60 * 60
AUDIODB_MIN_REQUEST_INTERVAL_SECONDS = 2.4
AUDIODB_MAX_QUEUE_SIZE = 2_000
TRACK_COVER_LOOKUP_VERSION = "2"
ARTIST_IMAGE_CACHE_BATCH_SIZE = 500


def clean_artist_name(name: str) -> str:
    """Return the lead artist only from a compound artist credit."""
    value = re.sub(
        r"\b(?:feat(?:uring)?|ft)(?:\.|\b).*$",
        "",
        name,
        flags=re.IGNORECASE,
    )
    value = re.split(r"\s*(?:&|,)\s*|\s+x\s+", value, maxsplit=1)[0]
    return re.sub(r"\s+", " ", value.strip(" \t-–—·•")).strip()


def normalize_artist_name(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name)
    normalized = "".join(
        character for character in normalized
        if not unicodedata.combining(character)
    )
    return "".join(character.casefold() for character in normalized if character.isalnum())


def track_cover_cache_key(artist: str, title: str) -> tuple[str, str, str]:
    normalized_artist = normalize_artist_name(clean_artist_name(artist))
    normalized_title = normalize_artist_name(title)
    if not normalized_artist or not normalized_title:
        return "", normalized_artist, normalized_title
    key = hashlib.sha256(
        f"{TRACK_COVER_LOOKUP_VERSION}\0{normalized_artist}\0{normalized_title}".encode()
    ).hexdigest()
    return key, normalized_artist, normalized_title


def artists_from_credit(credit: str) -> list[str]:
    """Keep the artist-page grouping while returning clean search candidates."""
    parts = re.split(
        r"\s*(?:,|;|/|&|\bfeat(?:uring)?\.?|\bft\.?|\bwith\b)\s*",
        credit,
        flags=re.IGNORECASE,
    )
    candidates: list[str] = []
    seen: set[str] = set()
    for part in parts:
        for delimited in re.split(r"\s+x\s+", part):
            for candidate in re.split(r"\s+and\s+", delimited, flags=re.IGNORECASE):
                cleaned = clean_artist_name(candidate)
                key = normalize_artist_name(cleaned)
                if cleaned and key and key not in seen:
                    seen.add(key)
                    candidates.append(cleaned)
    return candidates


def _validated_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    url = value.strip()
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not (
            parsed.hostname == "theaudiodb.com"
            or parsed.hostname.endswith(".theaudiodb.com")
        )
        or parsed.username
        or parsed.password
    ):
        return None
    return url


def _safe_error_summary(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} (status {exc.response.status_code})"
    return type(exc).__name__


def _fetch_json(
    endpoint: str,
    params: dict[str, str],
    request_json: Callable[[str, dict[str, str]], dict] | None,
) -> dict:
    if request_json is not None:
        return request_json(endpoint, params)
    api_key = os.environ.get("AUDIODB_API_KEY", AUDIODB_DEFAULT_API_KEY).strip()
    if not api_key or not re.fullmatch(r"[A-Za-z0-9_-]+", api_key):
        raise ValueError("AUDIODB_API_KEY must be a non-empty path-safe key")
    with httpx.Client(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
        response = client.get(
            f"{AUDIODB_BASE_URL}/{api_key}/{endpoint}",
            params=params,
        )
        response.raise_for_status()
        payload = _decode_json_response(response, endpoint)
    return payload if isinstance(payload, dict) else {}


def _decode_json_response(response: httpx.Response, endpoint: str) -> object:
    try:
        return response.json()
    except ValueError as exc:
        raise httpx.DecodingError(
            f"TheAudioDB returned invalid JSON for {endpoint}",
            request=response.request,
        ) from exc


def fetch_artist_image(
    name: str,
    request_json: Callable[[str, dict[str, str]], dict] | None = None,
) -> dict[str, str | None]:
    """Look up an artist and accept only a normalized exact-name match."""
    cleaned_name = clean_artist_name(name)
    normalized_name = normalize_artist_name(cleaned_name)
    if not normalized_name:
        raise ValueError("Artist name is empty after normalization")

    payload = _fetch_json("search.php", {"s": cleaned_name}, request_json)

    artists = payload.get("artists") if isinstance(payload, dict) else None
    if not isinstance(artists, list):
        return {
            "audiodb_id": None,
            "image_url": None,
            "banner_url": None,
            "status": "not_found",
        }

    for artist in artists:
        if not isinstance(artist, dict):
            continue
        result_name = artist.get("strArtist")
        if (
            not isinstance(result_name, str)
            or normalize_artist_name(clean_artist_name(result_name)) != normalized_name
        ):
            continue
        artist_id = artist.get("idArtist")
        return {
            "audiodb_id": str(artist_id) if artist_id is not None else None,
            "image_url": _validated_image_url(artist.get("strArtistThumb")),
            "banner_url": (
                _validated_image_url(artist.get("strArtistFanart"))
                or _validated_image_url(artist.get("strArtistBanner"))
            ),
            "status": "found",
        }

    return {
        "audiodb_id": None,
        "image_url": None,
        "banner_url": None,
        "status": "not_found",
    }


def fetch_track_cover(
    artist: str,
    title: str,
    album: str,
    request_json: Callable[[str, dict[str, str]], dict] | None = None,
) -> dict[str, str | None]:
    """Find an album thumbnail only when TheAudioDB confirms the artist."""
    cleaned_artist = clean_artist_name(artist)
    artist_key = normalize_artist_name(cleaned_artist)
    title_key = normalize_artist_name(title)
    if not artist_key or not title_key:
        raise ValueError("Track artist and title are required")

    album_name = album.strip()
    has_album_name = bool(
        album_name
        and normalize_artist_name(album_name) not in {"unknownalbum", "unknown"}
    )

    def matching_album_cover(payload: dict) -> dict[str, str | None] | None:
        albums = payload.get("album") if isinstance(payload, dict) else None
        if not isinstance(albums, list):
            return None
        album_key = normalize_artist_name(album_name)
        for result in albums:
            if not isinstance(result, dict):
                continue
            if (
                normalize_artist_name(
                    clean_artist_name(str(result.get("strArtist") or ""))
                )
                != artist_key
                or normalize_artist_name(str(result.get("strAlbum") or ""))
                != album_key
            ):
                continue
            cover_url = _validated_image_url(result.get("strAlbumThumb"))
            if cover_url:
                candidate_id = result.get("idAlbum")
                return {
                    "audiodb_album_id": (
                        str(candidate_id) if candidate_id is not None else None
                    ),
                    "cover_url": cover_url,
                    "status": "found",
                }
        return None

    provider_error: httpx.HTTPError | None = None

    if has_album_name:
        try:
            album_payload = _fetch_json(
                "searchalbum.php",
                {"s": cleaned_artist, "a": album_name},
                request_json,
            )
            album_match = matching_album_cover(album_payload)
            if album_match:
                return album_match
        except httpx.HTTPError as exc:
            if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in {
                400,
                403,
                404,
            }:
                provider_error = exc
            log.info(
                "TheAudioDB album search failed for %r (%s)",
                album_name,
                _safe_error_summary(exc),
            )

    album_id: str | None = None
    track_search_error: httpx.HTTPError | None = None

    def matching_album_id(payload: dict) -> str | None:
        tracks = payload.get("track") if isinstance(payload, dict) else None
        if not isinstance(tracks, list):
            return None
        for track in tracks:
            if not isinstance(track, dict):
                continue
            if (
                normalize_artist_name(
                    clean_artist_name(str(track.get("strArtist") or ""))
                )
                != artist_key
                or normalize_artist_name(str(track.get("strTrack") or ""))
                != title_key
            ):
                continue
            candidate_id = track.get("idAlbum")
            if candidate_id is not None and str(candidate_id).strip():
                return str(candidate_id).strip()
        return None

    try:
        payload = _fetch_json(
            "searchtrack.php",
            {"s": cleaned_artist, "t": title.strip()},
            request_json,
        )
    except httpx.HTTPError as exc:
        if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in {
            400,
            403,
            404,
        }:
            track_search_error = exc
            payload = {}
        else:
            log.info(
                "TheAudioDB title search unavailable for %r; trying free artist search",
                title,
            )
            payload = {}
    album_id = matching_album_id(payload)

    if album_id is None and (
        track_search_error is None
        or isinstance(track_search_error, httpx.DecodingError)
    ):
        try:
            payload = _fetch_json(
                "searchtrack.php", {"s": cleaned_artist}, request_json
            )
            track_search_error = None
            album_id = matching_album_id(payload)
        except httpx.HTTPError as exc:
            if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in {
                400,
                403,
                404,
            }:
                track_search_error = exc

    if album_id is not None:
        try:
            album_payload = _fetch_json("album.php", {"m": album_id}, request_json)
        except httpx.HTTPError as exc:
            if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in {
                400,
                403,
                404,
            }:
                provider_error = provider_error or exc
            log.info(
                "TheAudioDB album-ID lookup failed for %s (%s)",
                album_id,
                _safe_error_summary(exc),
            )
            album_payload = {}
        albums = album_payload.get("album") if isinstance(album_payload, dict) else None
        if isinstance(albums, list):
            for result in albums:
                if not isinstance(result, dict):
                    continue
                if (
                    normalize_artist_name(
                        clean_artist_name(str(result.get("strArtist") or ""))
                    )
                    != artist_key
                ):
                    continue
                candidate_id = result.get("idAlbum")
                if candidate_id is not None and str(candidate_id) != album_id:
                    continue
                cover_url = _validated_image_url(result.get("strAlbumThumb"))
                if cover_url:
                    return {
                        "audiodb_album_id": album_id,
                        "cover_url": cover_url,
                        "status": "found",
                    }

    if track_search_error is not None:
        raise track_search_error
    if provider_error is not None:
        raise provider_error

    return {
        "audiodb_album_id": album_id,
        "cover_url": None,
        "status": "not_found",
    }


def is_stale(record: dict[str, object] | None, now: datetime | None = None) -> bool:
    if record is None:
        return True
    fetched_at = record.get("fetched_at")
    if not isinstance(fetched_at, datetime):
        return True
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    max_age = (
        AUDIODB_NOT_FOUND_SECONDS
        if record.get("status") == "not_found"
        else AUDIODB_FRESH_SECONDS
    )
    return current - fetched_at >= timedelta(seconds=max_age)


def is_track_cover_stale(
    record: dict[str, object] | None, now: datetime | None = None
) -> bool:
    return is_stale(record, now)


def load_artist_image_cache(keys: set[str]) -> dict[str, dict[str, object]]:
    if not keys:
        return {}
    ordered_keys = sorted(keys)
    with SessionLocal() as session:
        if session.get_bind().dialect.name == "postgresql":
            cached = {}
            for offset in range(0, len(ordered_keys), ARTIST_IMAGE_CACHE_BATCH_SIZE):
                rows = session.execute(
                    text("""
                        SELECT normalized_artist_name,audiodb_id,image_url,banner_url,
                               status,fetched_at
                        FROM vervfy_rls.artist_images_for_names(:names)
                    """),
                    {
                        "names": ordered_keys[
                            offset:offset + ARTIST_IMAGE_CACHE_BATCH_SIZE
                        ]
                    },
                ).mappings().all()
                cached.update(
                    {row["normalized_artist_name"]: dict(row) for row in rows}
                )
            return cached

        cached = {}
        for offset in range(0, len(ordered_keys), ARTIST_IMAGE_CACHE_BATCH_SIZE):
            batch = ordered_keys[offset:offset + ARTIST_IMAGE_CACHE_BATCH_SIZE]
            rows = session.query(ArtistImage).filter(
                ArtistImage.normalized_artist_name.in_(batch)
            ).all()
            cached.update(
                {
                    row.normalized_artist_name: {
                        "normalized_artist_name": row.normalized_artist_name,
                        "audiodb_id": row.audiodb_id,
                        "image_url": row.image_url,
                        "banner_url": row.banner_url,
                        "status": row.status,
                        "fetched_at": row.fetched_at,
                    }
                    for row in rows
                }
            )
        return cached


def load_track_cover_cache(keys: set[str]) -> dict[str, dict[str, object]]:
    """Read shared cached track covers through the narrowly scoped RLS function."""
    if not keys:
        return {}
    ordered_keys = sorted(keys)
    with SessionLocal() as session:
        if session.get_bind().dialect.name == "postgresql":
            cached: dict[str, dict[str, object]] = {}
            for offset in range(0, len(ordered_keys), ARTIST_IMAGE_CACHE_BATCH_SIZE):
                batch = ordered_keys[offset:offset + ARTIST_IMAGE_CACHE_BATCH_SIZE]
                try:
                    rows = session.execute(
                        text("""
                            SELECT cache_key,normalized_artist,normalized_title,
                                   audiodb_album_id,cover_url,status,fetched_at
                            FROM vervfy_cover_cache.track_covers_for_keys(:keys)
                        """),
                        {"keys": batch},
                    ).mappings().all()
                except Exception:
                    session.rollback()
                    log.warning(
                        "Track-cover cache reader unavailable; falling back to provider lookup",
                        exc_info=True,
                    )
                    return {}
                cached.update({row["cache_key"]: dict(row) for row in rows})
            return cached

        cached = {}
        for offset in range(0, len(ordered_keys), ARTIST_IMAGE_CACHE_BATCH_SIZE):
            batch = ordered_keys[offset:offset + ARTIST_IMAGE_CACHE_BATCH_SIZE]
            rows = session.query(TrackCoverCache).filter(
                TrackCoverCache.cache_key.in_(batch)
            ).all()
            cached.update({
                row.cache_key: {
                    "cache_key": row.cache_key,
                    "normalized_artist": row.normalized_artist,
                    "normalized_title": row.normalized_title,
                    "audiodb_album_id": row.audiodb_album_id,
                    "cover_url": row.cover_url,
                    "status": row.status,
                    "fetched_at": row.fetched_at,
                }
                for row in rows
            })
        return cached


class TheAudioDBQueue:
    """One low-memory worker per backend process, globally throttled via Redis."""

    def __init__(self, rate_limiter: Callable[[str, int, int], bool]):
        self._rate_limiter = rate_limiter
        self._queue: queue.Queue[tuple[str, str, str, str, str]] = queue.Queue(
            maxsize=AUDIODB_MAX_QUEUE_SIZE
        )
        self._lock = threading.Lock()
        self._request_start_lock = threading.Lock()
        self._last_request_started = 0.0
        self._pending: set[str] = set()
        self._retry_after: dict[str, float] = {}
        self._worker_started = False

    def enqueue(self, name: str) -> bool:
        cleaned = clean_artist_name(name)
        key = normalize_artist_name(cleaned)
        if not key:
            return False
        return self._enqueue("artist", key, cleaned, "", "")

    def enqueue_track(self, artist: str, title: str, album: str) -> bool:
        key, _, _ = track_cover_cache_key(artist, title)
        if not key or normalize_artist_name(artist) in {"unknown", "unknownartist"}:
            return False
        cleaned_artist = clean_artist_name(artist)
        return self._enqueue(
            "track",
            key,
            cleaned_artist,
            title.strip(),
            album.strip(),
        )

    def lookup_track_cover(
        self, artist: str, title: str, album: str
    ) -> dict[str, str | None]:
        """Reuse a fresh shared result; otherwise refresh and persist it."""
        key, normalized_artist, normalized_title = track_cover_cache_key(
            artist, title
        )
        if not key:
            return {
                "audiodb_album_id": None,
                "cover_url": None,
                "status": "not_found",
            }
        cached = load_track_cover_cache({key}).get(key)
        if cached is not None and not is_track_cover_stale(cached):
            return {
                "audiodb_album_id": cached.get("audiodb_album_id"),
                "cover_url": cached.get("cover_url"),
                "status": str(cached.get("status") or "not_found"),
            }

        result = fetch_track_cover(artist, title, album, self._request_json)
        self._save_track(key, normalized_artist, normalized_title, result)
        return result

    def _enqueue(
        self, kind: str, key: str, first: str, second: str, third: str
    ) -> bool:
        pending_key = f"{kind}:{key}"
        with self._lock:
            if (
                pending_key in self._pending
                or self._retry_after.get(pending_key, 0) > time.monotonic()
            ):
                return False
            try:
                self._queue.put_nowait((kind, key, first, second, third))
            except queue.Full:
                log.warning("TheAudioDB queue is full; skipped %r", first)
                return False
            self._pending.add(pending_key)
            if not self._worker_started:
                self._worker_started = True
                threading.Thread(
                    target=self._run,
                    name="theaudiodb-lookup-queue",
                    daemon=True,
                ).start()
            return True

    def _save_artist(self, key: str, data: dict[str, str | None]) -> None:
        now = datetime.now(UTC)
        with SessionLocal() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(
                    text("""
                        SELECT vervfy_rls.save_artist_image(
                            :name,:audiodb_id,:image_url,:banner_url,:status,:fetched_at
                        )
                    """),
                    {
                        "name": key,
                        "audiodb_id": data["audiodb_id"],
                        "image_url": data["image_url"],
                        "banner_url": data["banner_url"],
                        "status": str(data["status"]),
                        "fetched_at": now,
                    },
                )
                session.commit()
                return
            row = session.get(ArtistImage, key)
            if row is None:
                row = ArtistImage(normalized_artist_name=key)
                session.add(row)
            row.audiodb_id = data["audiodb_id"]
            row.image_url = data["image_url"]
            row.banner_url = data["banner_url"]
            row.status = str(data["status"])
            row.fetched_at = now
            session.commit()

    def _save_track(
        self,
        key: str,
        normalized_artist: str,
        normalized_title: str,
        data: dict[str, str | None],
    ) -> None:
        now = datetime.now(UTC)
        with SessionLocal() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(
                    text("""
                        SELECT vervfy_rls.save_track_cover(
                            :key,:artist,:title,:album_id,:cover_url,:status,:fetched_at
                        )
                    """),
                    {
                        "key": key,
                        "artist": normalized_artist,
                        "title": normalized_title,
                        "album_id": data["audiodb_album_id"],
                        "cover_url": data["cover_url"],
                        "status": str(data["status"]),
                        "fetched_at": now,
                    },
                )
                session.commit()
                return
            row = session.get(TrackCoverCache, key)
            if row is None:
                row = TrackCoverCache(
                    cache_key=key,
                    normalized_artist=normalized_artist,
                    normalized_title=normalized_title,
                )
                session.add(row)
            row.audiodb_album_id = data["audiodb_album_id"]
            row.cover_url = data["cover_url"]
            row.status = str(data["status"])
            row.fetched_at = now
            session.commit()

    def _request_json(self, endpoint: str, params: dict[str, str]) -> dict:
        api_key = os.environ.get("AUDIODB_API_KEY", AUDIODB_DEFAULT_API_KEY).strip()
        if not api_key or not re.fullmatch(r"[A-Za-z0-9_-]+", api_key):
            raise ValueError("AUDIODB_API_KEY must be a non-empty path-safe key")

        # A transient HTML/empty response from the provider should not end an
        # otherwise recoverable cover lookup. Each retry still passes through
        # the shared global limiter and minimum request interval.
        for attempt in range(2):
            while True:
                with self._request_start_lock:
                    delay = AUDIODB_MIN_REQUEST_INTERVAL_SECONDS - (
                        time.monotonic() - self._last_request_started
                    )
                    if delay > 0:
                        time.sleep(delay)
                    try:
                        allowed = self._rate_limiter("theaudiodb:global", 25, 60)
                    except RuntimeError:
                        log.exception("TheAudioDB lookup skipped: rate limiter unavailable")
                        raise
                    if allowed:
                        self._last_request_started = time.monotonic()
                if allowed:
                    break
                time.sleep(60)

            try:
                with httpx.Client(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
                    response = client.get(
                        f"{AUDIODB_BASE_URL}/{api_key}/{endpoint}",
                        params=params,
                    )
                    response.raise_for_status()
                    payload = _decode_json_response(response, endpoint)
                if not isinstance(payload, dict):
                    return {}
                return payload
            except httpx.DecodingError:
                if attempt == 1:
                    raise
                log.warning(
                    "TheAudioDB returned an unreadable response for %s; retrying once",
                    endpoint,
                )
        return {}

    def _run(self) -> None:
        while True:
            kind, key, first, second, third = self._queue.get()
            pending_key = f"{kind}:{key}"
            try:
                try:
                    if kind == "artist":
                        self._save_artist(
                            key,
                            fetch_artist_image(first, self._request_json),
                        )
                    else:
                        self.lookup_track_cover(first, second, third)
                except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                    log.warning(
                        "TheAudioDB %s lookup failed for %r (%s)",
                        kind,
                        first,
                        _safe_error_summary(exc),
                    )
                    with self._lock:
                        self._pending.discard(pending_key)
                        self._retry_after[pending_key] = time.monotonic() + 60
                except Exception:
                    log.exception("Could not persist TheAudioDB %s data for %r", kind, first)
                    with self._lock:
                        self._pending.discard(pending_key)
                        self._retry_after[pending_key] = time.monotonic() + 60
                else:
                    with self._lock:
                        self._pending.discard(pending_key)
                        self._retry_after.pop(pending_key, None)
            finally:
                self._queue.task_done()
