"""PostgreSQL-backed music library; no durable data is written to disk."""
from __future__ import annotations

import base64
import hashlib
import io
import logging
import math
import os
import re
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFilter, ImageOps
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import load_only

import audio_store
import storage_lifecycle
import upload_queue
from db import TrackRecord, User, tenant_session
from design_tokens import PALETTE

log = logging.getLogger(__name__)

Image.MAX_IMAGE_PIXELS = int(os.environ.get("VERVFY_MAX_IMAGE_PIXELS", "12000000"))
try:
    from mutagen import File as MutagenFile
    from mutagen import MutagenError
    from mutagen.flac import Picture
    from mutagen.id3 import APIC, ID3
    from mutagen.mp3 import MP3
    MUTAGEN_AVAILABLE = True
    MUTAGEN_ERRORS = (MutagenError, OSError, ValueError, TypeError, AttributeError)
except ImportError:
    MUTAGEN_AVAILABLE = False
    MUTAGEN_ERRORS = (OSError, ValueError, TypeError, AttributeError)

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".mp4", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wav", ".weba"}
EXECUTABLE_UPLOAD_SUFFIXES = {
    ".php", ".phtml", ".phar", ".jsp", ".jspx", ".asp", ".aspx",
    ".cgi", ".pl", ".py", ".sh", ".js", ".html", ".htm",
}
BytesLike = bytes | bytearray | memoryview
@dataclass
class Track:
    id: str; filename: str; title: str; artist: str; album: str; duration: float; has_cover: bool; cover_source: str | None; custom_lyrics: str | None; audio_data: bytes; cover_data: bytes; cover_path: str | None; cover_url: str | None; media_version: uuid.UUID | None = None; cover_checked_at: datetime | None = None; embedded_cover_data: bytes | None = None; embedded_cover_checked: bool = False


class UploadQuotaExceeded(RuntimeError):
    """Raised when an upload no longer fits the account quota at commit time."""


class StaleUploadOperation(RuntimeError):
    """Upload attempt lost ownership of its processing job."""


class AudioUnavailableError(RuntimeError):
    """A track has neither a Storage object nor a legacy database audio blob."""


def _upload_claim(
    user_id: str, context: tuple[str, uuid.UUID, uuid.UUID]
) -> upload_queue.UploadJobClaim:
    job_id, processing_token, lease_token = context
    return upload_queue.UploadJobClaim(
        job_id=job_id,
        user_id=user_id,
        lease_token=lease_token,
        processing_token=processing_token,
        status="processing",
    )


def _normalized_track_metadata(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    without_marks = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return " ".join(re.sub(r"[^\w]+", " ", without_marks).split())


def _same_recording_metadata(
    track: TrackRecord,
    title: str,
    artist: str,
    duration: float,
) -> bool:
    return _same_recording_metadata_values(
        track.title, track.artist, track.duration, title, artist, duration
    )


def _same_recording_metadata_values(
    candidate_title: str,
    candidate_artist: str,
    candidate_duration: float,
    title: str,
    artist: str,
    duration: float,
) -> bool:
    return (
        duration > 0
        and candidate_duration > 0
        and abs(candidate_duration - duration) <= 2
        and _normalized_track_metadata(candidate_title)
        == _normalized_track_metadata(title)
        and _normalized_track_metadata(candidate_artist)
        == _normalized_track_metadata(artist)
    )


def track_id_for_bytes(data: BytesLike) -> str:
    return hashlib.sha256(data).hexdigest()


def track_id_for_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as audio_file:
        while chunk := audio_file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()

def make_placeholder_cover(title: str, size: int = 512) -> Image.Image:
    """Create title-specific abstract aura artwork for tracks without a cover."""
    seed = hashlib.sha256(title.strip().casefold().encode("utf-8")).digest()
    palettes = (
        (PALETTE["accent"][1:], PALETTE["deep"][1:]),
        (PALETTE["endpoint"][1:], PALETTE["accent"][1:]),
        (PALETTE["deep"][1:], PALETTE["endpoint"][1:]),
    )
    palette = palettes[seed[2] % len(palettes)]
    angle = int.from_bytes(seed[:2], "big") / 65535 * math.tau
    x = size * (0.5 + math.cos(angle) * 0.15)
    y = size * (0.5 + math.sin(angle) * 0.15)

    gradient = Image.linear_gradient("L").resize((size, size), Image.Resampling.BILINEAR)
    gradient = Image.blend(gradient, gradient.transpose(Image.Transpose.ROTATE_90), 0.5)
    image = ImageOps.colorize(gradient, PALETTE["background"], PALETTE["surface"]).convert("RGBA")
    glow = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(glow)
    for color, center, radius, alpha in (
        (palette[0], (x, y), size * 0.72, 150),
        (palette[1], (size - x, size - y), size * 0.58, 115),
    ):
        rgb = tuple(bytes.fromhex(color))
        draw.ellipse(
            (center[0] - radius, center[1] - radius, center[0] + radius, center[1] + radius),
            fill=(*rgb, alpha),
        )
    glow = glow.filter(ImageFilter.GaussianBlur(max(1, size * 0.18)))
    return Image.alpha_composite(image, glow).convert("RGB")

_NOISE_WORDS = {
    "official", "lyric", "lyrics", "video", "music", "audio", "visualizer",
    "visualiser", "hd", "hq", "4k", "performance", "clip",
}


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _strip_noise(text: str) -> str:
    """Remove "(Lyric Video)", "[Official Audio]" and similar YouTube tags."""
    def repl(match):
        words = re.findall(r"[a-z0-9]+", match.group(1).lower())
        return " " if words and all(word in _NOISE_WORDS for word in words) else match.group(0)

    return re.sub(r"\s+", " ", re.sub(r"[(\[]([^)\]]*)[)\]]", repl, text)).strip()


def _clean_title(title: str) -> str:
    title = re.sub(r"\s+(?:feat(?:uring)?|ft\.?|with)\s+.+$", "", title, flags=re.IGNORECASE).strip()
    title = re.sub(r"\s*[\[(][^)\]]*&[^)\]]*[)\]]", "", title).strip()
    cleaned = _strip_noise(title)
    cleaned = re.sub(
        r"\s*[\[(]from\b[^)\]]*\b(?:movie|film|soundtrack)[)\]]\s*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or title


def _is_channel(part: str) -> bool:
    return bool(re.search(r"vevo", part, re.IGNORECASE))


def _channel_to_artist(part: str) -> str:
    """'TateMcRaeVEVOTate McRae' -> 'Tate McRae'; 'TheWeekndVEVO' -> 'TheWeeknd'."""
    pieces = [piece.strip() for piece in re.split(r"vevo", part, flags=re.IGNORECASE) if piece.strip()]
    if not pieces:
        return part.strip()
    return ([piece for piece in pieces if " " in piece] or pieces)[0]


def _parse_filename(filename: str):
    stem = os.path.splitext(os.path.basename(filename))[0]
    stem = re.sub(r"\s*(?:\[[A-Za-z0-9_-]{11}\]|\([A-Za-z0-9_-]{11}\))$", "", stem)
    underscore_parts = [part.strip() for part in stem.split("_")]
    if (
        len(underscore_parts) == 2
        and all(underscore_parts)
        and not re.search(r"\s[-–—]\s|[|｜]", stem)
    ):
        return _clean_title(underscore_parts[1]), underscore_parts[0]
    stem = re.sub(r"\s+", " ", stem.replace("_", " ")).strip()
    if re.search(r"[|｜]", stem):
        title, artist = (part.strip() for part in re.split(r"\s*[|｜]\s*", stem, maxsplit=1))
        if title and artist:
            return _clean_title(title), artist
    parts = [part.strip() for part in re.split(r"\s[-–—]\s", stem) if part.strip()]
    topic = len(parts) > 2 and parts[-1].lower() == "topic"
    if topic:
        parts.pop()
        return (_strip_noise(" - ".join(parts[:-1])) or parts[0]), parts[-1]
    if len(parts) < 2:
        return (_strip_noise(stem) or stem), "Unknown Artist"

    first, second = parts[0], parts[1]
    if (
        _is_channel(second)
        or (_strip_noise(first) != first and _strip_noise(second) == second)
        or re.match(r"^[A-Z]{2}\s+[A-Z]", second)
    ):
        artist = _channel_to_artist(second) if _is_channel(second) else second
        title = first
    else:
        artist, rest = (_channel_to_artist(first) if _is_channel(first) else first), parts[1:]
        if len(rest) > 1 and (_is_channel(rest[-1]) or _squash(rest[-1]) == _squash(artist)):
            rest = rest[:-1]
        title = " - ".join(rest)
    return _clean_title(title), artist

def _tag_text(value, fallback: str, *, join_values: bool = False) -> str:
    if value is None:
        return fallback
    values = value if isinstance(value, (list, tuple)) else [value]
    normalized = list(dict.fromkeys(
        text for item in values if (text := str(item).strip())
    ))
    if not normalized:
        return fallback
    return "; ".join(normalized) if join_values else normalized[0]


def _extract_cover(path: str, ext: str) -> Image.Image | None:
    """Read embedded artwork from the formats mutagen exposes differently."""
    try:
        if ext == ".mp3":
            for tag in ID3(path).values():
                if isinstance(tag, APIC) and tag.data:
                    return Image.open(io.BytesIO(tag.data)).convert("RGB")
        audio = MutagenFile(path)
        if audio is None:
            return None
        if ext in {".m4a", ".mp4"}:
            covers = (getattr(audio, "tags", None) or {}).get("covr") or []
            if covers:
                return Image.open(io.BytesIO(bytes(covers[0]))).convert("RGB")
        elif ext == ".flac":
            pictures = getattr(audio, "pictures", None) or []
            if pictures and pictures[0].data:
                return Image.open(io.BytesIO(pictures[0].data)).convert("RGB")
        elif ext in {".ogg", ".oga", ".opus"}:
            pictures = (getattr(audio, "tags", None) or {}).get("metadata_block_picture") or []
            if pictures:
                picture = Picture(base64.b64decode(str(pictures[0])))
                if picture.data:
                    return Image.open(io.BytesIO(picture.data)).convert("RGB")
    except (OSError, ValueError, TypeError, Image.DecompressionBombError):
        return None
    return None

class Library:
    def __init__(self, user_id: str): self.user_id = user_id

    @staticmethod
    def _track(row: TrackRecord, include_audio: bool = False, include_cover: bool = False) -> Track:
        return Track(
            row.id,
            row.filename,
            row.title,
            row.artist,
            row.album,
            row.duration,
            row.has_cover,
            row.cover_source,
            row.custom_lyrics,
            bytes(row.audio_data) if include_audio and row.audio_data is not None else b"",
            bytes(row.cover_data) if include_cover and row.cover_data is not None else b"",
            row.cover_path,
            row.cover_url,
            row.media_version,
            row.cover_checked_at,
        )

    def list_tracks(self):
        with tenant_session(self.user_id) as s:
            selected = [
                TrackRecord.id,
                TrackRecord.filename,
                TrackRecord.title,
                TrackRecord.artist,
                TrackRecord.album,
                TrackRecord.duration,
                TrackRecord.has_cover,
                TrackRecord.cover_source,
                TrackRecord.custom_lyrics,
                TrackRecord.cover_path,
                TrackRecord.cover_url,
            ]
            rows = s.scalars(select(TrackRecord).options(load_only(*selected)).where(TrackRecord.user_id == self.user_id)).all()
            return sorted((self._track(r) for r in rows), key=lambda t: (t.artist.lower(), t.title.lower()))

    def upload_preflight(self, track_id: str) -> tuple[int, int, bool]:
        with tenant_session(self.user_id) as session:
            existing = session.scalar(
                select(TrackRecord.id).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            )
            if existing is not None:
                return 0, 0, True
            track_count, active_bytes = session.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(TrackRecord.size_bytes), 0),
                ).where(TrackRecord.user_id == self.user_id)
            ).one()
            if audio_store.enabled():
                storage_lifecycle.bound_transaction(session)
                active_bytes = max(
                    active_bytes,
                    storage_lifecycle.retained_bytes_for_session(
                        self.user_id, session
                    ),
                )
            return int(active_bytes or 0), int(track_count or 0), False

    def get(self, track_id: str, include_audio: bool = False, include_cover: bool = False):
        with tenant_session(self.user_id) as s:
            selected = [
                TrackRecord.id,
                TrackRecord.filename,
                TrackRecord.title,
                TrackRecord.artist,
                TrackRecord.album,
                TrackRecord.duration,
                TrackRecord.has_cover,
                TrackRecord.cover_source,
                TrackRecord.custom_lyrics,
                TrackRecord.cover_path,
                TrackRecord.cover_url,
            ]
            if include_audio:
                selected.append(TrackRecord.audio_data)
            if include_cover:
                selected.append(TrackRecord.cover_data)
            row = s.scalar(select(TrackRecord).options(load_only(*selected)).where(TrackRecord.id == track_id, TrackRecord.user_id == self.user_id))
            return self._track(row, include_audio=include_audio, include_cover=include_cover) if row else None

    def count_tracks(self) -> int:
        with tenant_session(self.user_id) as s:
            return s.scalar(select(func.count()).select_from(TrackRecord).where(TrackRecord.user_id == self.user_id)) or 0

    def total_bytes(self) -> int:
        with tenant_session(self.user_id) as s:
            active_bytes = s.scalar(
                select(func.sum(TrackRecord.size_bytes)).where(TrackRecord.user_id == self.user_id)
            ) or 0
        if audio_store.enabled():
            return max(active_bytes, storage_lifecycle.retained_bytes(self.user_id))
        return active_bytes

    def usage_summary(self) -> tuple[int, int]:
        """Return active bytes and track count from one tenant transaction."""
        with tenant_session(self.user_id) as session:
            track_count, active_bytes = session.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(TrackRecord.size_bytes), 0),
                ).where(TrackRecord.user_id == self.user_id)
            ).one()
            if audio_store.enabled():
                storage_lifecycle.bound_transaction(session)
                active_bytes = max(
                    active_bytes,
                    storage_lifecycle.retained_bytes_for_session(
                        self.user_id, session
                    ),
                )
            return int(active_bytes or 0), int(track_count or 0)

    def set_custom_lyrics(self, track_id: str, lyrics: str):
        with tenant_session(self.user_id) as s:
            row = s.get(TrackRecord, {"id": track_id, "user_id": self.user_id})
            if not row:
                return None
            row.custom_lyrics = lyrics
            s.commit()
            return self._track(row)

    def add_upload(
        self,
        filename: str,
        data: BytesLike,
        *,
        quota_bytes: int | None = None,
        max_tracks: int | None = None,
        storage_path_override: str | None = None,
        b2_adapter=None,
    ):
        storage_lifecycle.require_storage_writes_enabled()
        path = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=os.path.splitext(filename)[1], delete=False
            ) as audio_file:
                path = audio_file.name
                audio_file.write(data)
            return self.add_upload_file(
                filename,
                path,
                quota_bytes=quota_bytes,
                max_tracks=max_tracks,
                storage_path_override=storage_path_override,
                b2_adapter=b2_adapter,
            )
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    log.warning("Could not remove temporary audio file %s", path)

    def add_upload_file(
        self,
        filename: str,
        path: str,
        *,
        quota_bytes: int | None = None,
        max_tracks: int | None = None,
        storage_path_override: str | None = None,
        precomputed_track_id: str | None = None,
        job_context: tuple[str, uuid.UUID, uuid.UUID] | None = None,
        b2_adapter=None,
    ):
        storage_lifecycle.require_storage_writes_enabled()
        if storage_path_override is not None:
            raise ValueError("Direct storage adoption is retired; staged audio must be copied")
        safe=os.path.basename(filename.replace("\\","/")).replace("\x00","") or "upload.mp3"
        suffixes = Path(safe).suffixes
        if (
            os.path.splitext(safe)[1].lower() not in AUDIO_EXTENSIONS
            or any(suffix.lower() in EXECUTABLE_UPLOAD_SUFFIXES for suffix in suffixes)
        ):
            return None
        if precomputed_track_id is None:
            track_id = track_id_for_file(path)
        elif re.fullmatch(r"[a-f0-9]{64}", precomputed_track_id):
            track_id = precomputed_track_id
        else:
            raise ValueError("Invalid precomputed track ID")
        size_bytes=os.path.getsize(path)
        with tenant_session(self.user_id) as s:
            storage_lifecycle.bound_transaction(s)
            old=s.get(TrackRecord,{"id":track_id,"user_id":self.user_id})
            if old and job_context is None:return self._track(old)
        meta=self._read_metadata_path(safe,path)
        if not meta:return None
        title,artist,album,duration,cover,has_cover=meta
        with tenant_session(self.user_id) as s:
            storage_lifecycle.bound_transaction(s)
            duplicate = self._find_duplicate_recording(s, title, artist, duration)
            if duplicate is not None and job_context is None:
                return self._track(duplicate)
        try:
            cover.thumbnail((600,600), Image.Resampling.LANCZOS)
            output=io.BytesIO()
            cover.save(output,format="JPEG",quality=90)
        except (OSError, ValueError, TypeError, Image.DecompressionBombError):
            if not has_cover:
                raise
            log.warning("Could not encode cover for %r by %r; using placeholder", title, artist, exc_info=True)
            has_cover=False
            output=io.BytesIO()
            make_placeholder_cover(title).save(output,format="JPEG",quality=90)
        # Fail fast before irreversible storage allocation. The final check
        # under the owner lock below remains authoritative for races.
        with tenant_session(self.user_id) as s:
            storage_lifecycle.bound_transaction(s)
            if s.get(User, self.user_id) is None:
                raise RuntimeError("Account no longer exists")
            if job_context is not None and not upload_queue.validate_upload_job_claim(
                s, _upload_claim(self.user_id, job_context)
            ):
                raise StaleUploadOperation("Upload job no longer owns this attempt")
            duplicate = s.get(TrackRecord, {"id": track_id, "user_id": self.user_id})
            if duplicate is None:
                duplicate = self._find_duplicate_recording(s, title, artist, duration)
            if duplicate is not None and job_context is None:
                return self._track(duplicate)
            if duplicate is not None and job_context is not None:
                # A queued duplicate needs no second audio object. Complete its
                # fenced job while retaining the staged allocation for cleanup.
                owner = s.get(User, self.user_id, with_for_update=True)
                claim = _upload_claim(self.user_id, job_context)
                if owner is None or not upload_queue.complete_upload_job(
                    s, claim, duplicate.id, None
                ):
                    raise StaleUploadOperation("Upload job no longer owns this attempt")
                s.commit()
                return self._track(duplicate)
            if duplicate is None:
                current_count, current_bytes = s.execute(
                    select(
                        func.count(),
                        func.coalesce(func.sum(TrackRecord.size_bytes), 0),
                    ).where(TrackRecord.user_id == self.user_id)
                ).one()
                if max_tracks is not None and current_count >= max_tracks:
                    raise UploadQuotaExceeded()
                if audio_store.enabled():
                    current_bytes = max(
                        current_bytes,
                        storage_lifecycle.retained_bytes_for_session(
                            self.user_id, s
                        ),
                    )
                if quota_bytes is not None and current_bytes + size_bytes > quota_bytes:
                    raise UploadQuotaExceeded()

        if b2_adapter is None:
            raise audio_store.StorageError(
                "Backblaze B2 is required for new audio uploads"
            )

        object_id = None
        recording_reservation = None
        from b2_storage import MAX_OBJECT
        if size_bytes > MAX_OBJECT:
            raise UploadQuotaExceeded()
        b2_adapter.prepare_upload(self.user_id)
        extension=os.path.splitext(safe)[1].lower().lstrip('.')
        content_type = audio_store.guess_content_type(safe)
        with tenant_session(self.user_id) as s:
            storage_lifecycle.bound_transaction(s)
            postgres_storage = s.bind.dialect.name == "postgresql"
        if postgres_storage:
            recording_reservation = storage_lifecycle.begin_recording_upload(
                self.user_id,
                track_id,
                _normalized_track_metadata(title),
                _normalized_track_metadata(artist),
                duration,
                "b2",
                path,
                content_type,
                extension,
            )
        try:
            if recording_reservation is not None:
                storage_lifecycle.prepare_recording_upload(
                    self.user_id, track_id, recording_reservation.lease_token
                )
                object_id = b2_adapter.upload_recording(
                    self.user_id,
                    recording_reservation,
                    Path(path).read_bytes(),
                )
                storage_lifecycle.complete_recording_storage(
                    self.user_id, track_id, recording_reservation.lease_token
                )
            else:
                object_id = b2_adapter.upload(
                    self.user_id,
                    Path(path).read_bytes(),
                    content_type,
                    _prepared=True,
                )
            if not object_id:
                raise audio_store.StorageError(
                    "Backblaze B2 upload was not confirmed"
                )
        except BaseException:
            if recording_reservation is not None:
                storage_lifecycle.release_recording_upload(
                    self.user_id, track_id, recording_reservation.lease_token
                )
            raise
        # B2 audio keeps artwork separately from its audio object.
        row=TrackRecord(id=track_id,user_id=self.user_id,filename=safe,title=title,artist=artist,album=album,duration=duration,has_cover=has_cover,cover_source="embedded" if has_cover else "generated",cover_url=None,audio_data=None,storage_path=None,size_bytes=size_bytes,cover_data=None,cover_path=None)
        try:
            with tenant_session(self.user_id) as s:
                storage_lifecycle.bound_transaction(s)
                owner=s.get(User,self.user_id,with_for_update=True)
                if owner is None:raise RuntimeError("Account no longer exists")
                claim = None
                if job_context is not None:
                    claim = _upload_claim(self.user_id, job_context)
                    if not upload_queue.validate_upload_job_claim(s, claim):
                        raise StaleUploadOperation("Upload job no longer owns this attempt")
                duplicate=s.get(TrackRecord,{'id':track_id,'user_id':self.user_id})
                if duplicate is None:duplicate=self._find_duplicate_recording(s,title,artist,duration)
                if duplicate is None:
                    current_count, current_bytes = s.execute(
                        select(
                            func.count(),
                            func.coalesce(func.sum(TrackRecord.size_bytes), 0),
                        ).where(TrackRecord.user_id == self.user_id)
                    ).one()
                    # The new audio reservation is already included in retained_bytes().
                    # Adding size_bytes again would charge this upload twice.
                    accounted_bytes = current_bytes + size_bytes
                    if audio_store.enabled():
                        accounted_bytes = max(
                            accounted_bytes,
                            storage_lifecycle.retained_bytes_for_session(
                                self.user_id, s
                            ),
                        )
                    if ((quota_bytes is not None and accounted_bytes > quota_bytes)
                        or (max_tracks is not None and current_count>=max_tracks)):
                        raise UploadQuotaExceeded()
                    s.add(row)
                    chosen=row
                else:chosen=duplicate
                s.flush()
                if object_id is not None and duplicate is None:
                    b2_adapter.link_ready_track(s, track_id, object_id)
                if recording_reservation is not None and duplicate is None:
                    storage_lifecycle.finalize_recording_upload(
                        s, track_id, recording_reservation.lease_token
                    )
                s.refresh(chosen,["media_version"])
                if claim is not None and not upload_queue.complete_upload_job(
                    s,
                    claim,
                    chosen.id,
                    chosen.media_version if duplicate is None else None,
                ):
                    raise StaleUploadOperation("Upload job no longer owns this attempt")
                s.commit()
                track = self._track(chosen)
                if duplicate is None:
                    track.embedded_cover_checked = True
                    if has_cover:
                        track.embedded_cover_data = output.getvalue()
            if duplicate is not None and recording_reservation is not None:
                storage_lifecycle.release_recording_upload(
                    self.user_id, track_id, recording_reservation.lease_token
                )
            return track
        except BaseException:
            if recording_reservation is not None:
                storage_lifecycle.release_recording_upload(
                    self.user_id, track_id, recording_reservation.lease_token
                )
            raise

    def _find_duplicate_recording(
        self, session, title: str, artist: str, duration: float
    ) -> TrackRecord | None:
        candidates = session.execute(
            select(
                TrackRecord.id,
                TrackRecord.title,
                TrackRecord.artist,
                TrackRecord.duration,
            ).where(TrackRecord.user_id == self.user_id)
        )
        matching = [
            (abs(candidate_duration - duration), track_id)
            for track_id, candidate_title, candidate_artist, candidate_duration in candidates
            if _same_recording_metadata_values(
                candidate_title,
                candidate_artist,
                candidate_duration,
                title,
                artist,
                duration,
            )
        ]
        if not matching:
            return None
        _, track_id = min(matching, key=lambda match: (match[0], match[1]))
        return session.get(TrackRecord, {"id": track_id, "user_id": self.user_id})

    def remove(self, track_id: str):
        storage_lifecycle.require_storage_writes_enabled()
        from db import Favorite, Playlist, PlaylistTrack
        with tenant_session(self.user_id) as s:
            row=s.get(TrackRecord,{"id":track_id,"user_id":self.user_id})
            if not row:return False
            s.delete(row)
            s.query(Favorite).filter_by(user_id=self.user_id,track_id=track_id).delete()
            owned_playlist_ids = s.scalars(select(Playlist.id).where(Playlist.user_id == self.user_id)).all()
            if owned_playlist_ids:
                s.query(PlaylistTrack).filter(
                    PlaylistTrack.playlist_id.in_(owned_playlist_ids),
                    PlaylistTrack.track_id == track_id,
                ).delete(synchronize_session=False)
            s.commit()
        return True

    def cover_storage_path(self, track_id: str) -> str | None:
        with tenant_session(self.user_id) as s:
            return s.scalar(
                select(TrackRecord.cover_path).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            )

    def _delete_unreferenced_cover(self, path: str | None) -> None:
        """Retained for compatibility; lifecycle outbox owns physical cleanup."""
        del path

    def cover_bytes(self, track_id: str):
        with tenant_session(self.user_id) as s:
            row = s.execute(
                select(TrackRecord.cover_data).where(TrackRecord.id == track_id, TrackRecord.user_id == self.user_id)
            ).scalar_one_or_none()
            return bytes(row) if row is not None else b""

    def cover_jpeg(self, track_id: str, size: int=512):
        with tenant_session(self.user_id) as s:
            row = s.execute(
                select(TrackRecord.cover_data, TrackRecord.title, TrackRecord.cover_source).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            ).one_or_none()
        if row is None:
            return b""
        cover_data, title, cover_source = row
        if cover_source in {"unknown", "generated", "placeholder", None} or not cover_data:
            image = make_placeholder_cover(title)
        else:
            image = Image.open(io.BytesIO(bytes(cover_data))).convert("RGB")
        image = ImageOps.fit(image, (size, size), method=Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=90)
        return output.getvalue()

    def _attach_cover(self, track_id, version, **values):
        """CAS a prepared cover in a short, bounded transaction; no Storage I/O."""
        storage_lifecycle.require_storage_writes_enabled()
        with tenant_session(self.user_id) as session:
            storage_lifecycle.bound_transaction(session)
            row = session.get(TrackRecord, {"id": track_id, "user_id": self.user_id}, with_for_update=True)
            if row is None or row.media_version != version:
                return None
            for field, value in values.items():
                setattr(row, field, value)
            row.media_version = uuid.uuid4()
            session.flush()
            session.refresh(row, ["media_version"])
            session.commit()
            return self._track(row)

    def set_user_cover(self, track_id: str, cover_data: bytes):
        return self.set_track_cover(track_id, cover_data, source="user")

    def set_track_cover(
        self,
        track_id: str,
        cover_data: bytes,
        *,
        source: str,
        require_managed: bool = False,
        expected_version: uuid.UUID | None = None,
    ):
        if source not in {"user", "embedded"}:
            raise ValueError("Unsupported track cover source")
        storage_lifecycle.require_storage_writes_enabled()
        snapshot = self.get(track_id)
        if snapshot is None or (expected_version is not None and snapshot.media_version != expected_version):
            return None
        if require_managed and not audio_store.enabled():
            raise audio_store.SupabaseStorageUnavailable(
                "Managed Supabase cover storage is required for this fallback"
            )
        path = storage_lifecycle.upload_bytes(self.user_id, 'track-cover', cover_data) if audio_store.enabled() else None
        return self._attach_cover(track_id, snapshot.media_version, cover_data=None if path else cover_data,
            cover_path=path, has_cover=True, cover_source=source, cover_url=None)

    def set_album_user_cover(self, track_id: str, cover_data: bytes, *, replace_user_covers: bool = False) -> int | None:
        storage_lifecycle.require_storage_writes_enabled()
        anchor = self.get(track_id)
        if anchor is None:
            return None
        if not anchor.album.strip() or re.fullmatch(r'unknown album', anchor.album.strip(), re.IGNORECASE):
            return 0
        with tenant_session(self.user_id) as session:
            storage_lifecycle.bound_transaction(session)
            snapshots = dict(session.execute(select(TrackRecord.id, TrackRecord.media_version).where(
                TrackRecord.user_id == self.user_id, TrackRecord.artist == anchor.artist,
                TrackRecord.album == anchor.album)).all())
        path = storage_lifecycle.upload_bytes(self.user_id, 'album-cover', cover_data) if audio_store.enabled() else None
        with tenant_session(self.user_id) as session:
            storage_lifecycle.bound_transaction(session)
            if session.get(User, self.user_id, with_for_update=True) is None:
                return None
            rows = session.scalars(select(TrackRecord).where(TrackRecord.user_id == self.user_id,
                TrackRecord.id.in_(snapshots)).order_by(TrackRecord.id).with_for_update()).all()
            if not any(row.id == track_id and row.media_version == anchor.media_version for row in rows):
                return 0
            count = 0
            for row in rows:
                if row.media_version != snapshots[row.id] or (row.cover_source == 'user' and not replace_user_covers):
                    continue
                row.media_version = uuid.uuid4()
                row.cover_data = None if path else cover_data
                row.cover_path = path
                row.has_cover = True
                row.cover_source = 'user'
                row.cover_url = None
                count += 1
            session.commit()
            return count

    def remove_user_cover(self, track_id: str):
        storage_lifecycle.require_storage_writes_enabled()
        snapshot = self.get(track_id)
        if snapshot is None:
            return None
        try:
            audio, filename = self.audio_bytes(track_id)
        except AudioUnavailableError:
            audio, filename = b'', None
        embedded = None
        if audio and filename:
            path = None
            try:
                with tempfile.NamedTemporaryFile(suffix=os.path.splitext(filename)[1], delete=False) as source:
                    path = source.name
                    source.write(audio)
                embedded = _extract_cover(path, os.path.splitext(filename)[1].lower())
            finally:
                if path:
                    os.unlink(path)
        if embedded is not None:
            embedded.thumbnail((600, 600), Image.Resampling.LANCZOS)
            image = embedded.convert('RGB')
        else:
            image = make_placeholder_cover(snapshot.title)
        output = io.BytesIO()
        image.save(output, format='JPEG', quality=90)
        data = output.getvalue()
        path = storage_lifecycle.upload_bytes(self.user_id, 'track-cover', data) if embedded is not None and audio_store.enabled() else None
        return self._attach_cover(track_id, snapshot.media_version, cover_data=None if path else data,
            cover_path=path, cover_url=None, has_cover=embedded is not None,
            cover_source='embedded' if embedded is not None else 'placeholder')

    def update_metadata(self, track_id: str, title: str, artist: str, album: str):
        with tenant_session(self.user_id) as s:
            storage_lifecycle.bound_transaction(s)
            row = s.get(TrackRecord, {"id": track_id, "user_id": self.user_id})
            if row is None:
                return None
            row.media_version = uuid.uuid4()
            row.title = title
            row.artist = artist
            row.album = album
            s.commit()
            return self._track(row)

    def audio_info(self, track_id: str):
        """``(filename, size_bytes, storage_path)`` or None — never touches the audio itself."""
        with tenant_session(self.user_id) as s:
            return s.execute(
                select(TrackRecord.filename, TrackRecord.size_bytes, TrackRecord.storage_path).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            ).one_or_none()

    def ensure_audio_storage(self, track_id: str) -> str | None:
        """Move one legacy audio blob to Storage and return its stable object path."""
        storage_lifecycle.require_storage_writes_enabled()
        with tenant_session(self.user_id) as session:
            storage_lifecycle.bound_transaction(session)
            row = session.execute(
                select(TrackRecord.filename, TrackRecord.storage_path, TrackRecord.media_version).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            ).one_or_none()
            if row is None:
                return None
            filename, storage_path, version = row
            if storage_path:
                return storage_path
            audio_data = session.scalar(
                select(TrackRecord.audio_data).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            )
            if audio_data is None:
                raise AudioUnavailableError(
                    f"Track {track_id} has no audio in Storage or the database."
                )
            data = bytes(audio_data)

        if not data:
            raise AudioUnavailableError(
                f"Track {track_id} has no audio in Storage or the database."
            )

        size = len(data)
        extension=os.path.splitext(filename)[1].lower().lstrip('.')
        storage_path = storage_lifecycle.upload_bytes(self.user_id,'audio',data,audio_store.guess_content_type(filename),extension)
        del data, audio_data, row

        with tenant_session(self.user_id) as session:
            storage_lifecycle.bound_transaction(session)
            result = session.execute(
                update(TrackRecord)
                .where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                    TrackRecord.storage_path.is_(None),
                    TrackRecord.media_version == version,
                )
                .values(storage_path=storage_path, size_bytes=size)
            )
            session.commit()
            if result.rowcount == 1:
                return storage_path
            return session.scalar(
                select(TrackRecord.storage_path).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            )

    def storage_paths(self) -> list[str]:
        """Every Storage object this user owns (used when deleting an account)."""
        with tenant_session(self.user_id) as s:
            return list(s.scalars(select(TrackRecord.storage_path).where(
                TrackRecord.user_id == self.user_id, TrackRecord.storage_path.is_not(None))).all())

    def read_range(self, track_id: str, start: int, end: int, info=None):
        """Bytes ``start..end`` (inclusive) of a track, fetching only that slice.

        Storage-backed tracks do a ranged request; legacy tracks whose audio is
        still in Postgres use ``substr`` so the database sends just the slice.
        """
        if info is None:
            info = self.audio_info(track_id)
        if info is None:
            return None
        if info.storage_path:
            return audio_store.read_range(info.storage_path, start, end)
        with tenant_session(self.user_id) as s:
            data = s.scalar(
                select(func.substr(TrackRecord.audio_data, start + 1, end - start + 1)).where(
                    TrackRecord.id == track_id,
                    TrackRecord.user_id == self.user_id,
                )
            )
        if data is None:
            raise AudioUnavailableError(f"Track {track_id} has no audio in Storage or the database.")
        return bytes(data)

    def audio_bytes(self, track_id: str, max_bytes: int | None = None):
        """``(data, filename)``.  Prefer :meth:`read_range`; this reads the whole file when ``max_bytes`` is None."""
        info = self.audio_info(track_id)
        if info is None:
            return None, None
        filename, size, path = info.filename, info.size_bytes, info.storage_path
        if max_bytes is not None:
            if max_bytes <= 0:
                return b"", filename
            end = max_bytes - 1
            if path and size:
                end = min(end, size - 1)
            return self.read_range(track_id, 0, end), filename
        if path:
            return audio_store.read_range(path, 0, max(size - 1, 0)), filename
        with tenant_session(self.user_id) as s:
            data = s.scalar(select(TrackRecord.audio_data).where(
                TrackRecord.id == track_id, TrackRecord.user_id == self.user_id))
        if data is None:
            raise AudioUnavailableError(f"Track {track_id} has no audio in Storage or the database.")
        return bytes(data), filename

    def embedded_cover(self, track_id: str, *, b2_adapter=None) -> bytes | None:
        info = self.audio_info(track_id)
        if info is None:
            return None
        filename, size, storage_path = info
        path = None
        from b2_storage import B2TrackUnmapped
        from cover_art import embedded_cover

        try:
            with tempfile.NamedTemporaryFile(
                suffix=os.path.splitext(filename)[1], delete=False
            ) as audio_file:
                path = audio_file.name
                b2_audio = None
                if b2_adapter is not None:
                    try:
                        b2_audio = b2_adapter.track_audio_prefix(
                            self.user_id, track_id, 2 * 1024 * 1024
                        )
                    except B2TrackUnmapped:
                        pass  # Continue with the track’s existing storage reference.
                if b2_audio is not None:
                    audio_file.write(b2_audio)
                    audio_file.flush()
                    try:
                        image = embedded_cover(path)
                    except (OSError, ValueError):
                        image = None
                    if image is not None:
                        return image
                    # Artwork lookup must stay bounded on B2. A missing cover
                    # is cheaper to report than downloading the whole track.
                    return None
                elif storage_path:
                    slice_size = 2 * 1024 * 1024
                    first_slice = (
                        audio_store.read_range(
                            storage_path, 0, min(size, slice_size) - 1
                        )
                        if size
                        else b""
                    )
                    audio_file.write(first_slice)
                    audio_file.flush()
                    try:
                        image = embedded_cover(path)
                    except (OSError, ValueError):
                        image = None
                    if image is not None:
                        return image
                    if size <= slice_size:
                        return None
                    audio_file.seek(0)
                    audio_file.truncate()
                    audio_store.download_to_file(storage_path, path, size)
                else:
                    with tenant_session(self.user_id) as session:
                        legacy_audio_exists = session.scalar(select(
                            TrackRecord.audio_data.is_not(None)
                        ).where(
                            TrackRecord.user_id == self.user_id,
                            TrackRecord.id == track_id,
                        ))
                        if legacy_audio_exists:
                            offset = 0
                            while offset < size:
                                chunk = session.scalar(
                                    select(func.substr(TrackRecord.audio_data, offset + 1, 64 * 1024)).where(
                                        TrackRecord.user_id == self.user_id,
                                        TrackRecord.id == track_id,
                                    )
                                )
                                if not chunk:
                                    break
                                audio_file.write(bytes(chunk))
                                offset += len(chunk)
                    if not legacy_audio_exists:
                        return None
            try:
                return embedded_cover(path)
            except (OSError, ValueError):
                return None
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    log.warning("Could not remove temporary audio file %s", path)

    def claim_cover_resolution(
        self,
        track_id: str,
        *,
        force: bool = False,
        cooldown: timedelta = timedelta(hours=24),
    ) -> bool:
        """Atomically mark an eligible track as attempted within the cooldown."""
        now = datetime.now(UTC)
        statement = update(TrackRecord).where(
            TrackRecord.id == track_id,
            TrackRecord.user_id == self.user_id,
        )
        if force:
            # Force skips the normal 24-hour cooldown, while this short claim
            # window still deduplicates simultaneous requests across workers.
            statement = statement.where(
                or_(
                    TrackRecord.cover_checked_at.is_(None),
                    TrackRecord.cover_checked_at <= now - timedelta(seconds=60),
                )
            )
        else:
            statement = statement.where(
                or_(
                    TrackRecord.cover_checked_at.is_(None),
                    TrackRecord.cover_checked_at <= now - cooldown,
                )
            )
        with tenant_session(self.user_id) as session:
            result = session.execute(
                statement.values(cover_checked_at=now)
            )
            session.commit()
            return result.rowcount == 1

    def set_resolved_cover(self, track_id: str, source: str, image: bytes | None = None,
                           url: str | None = None, *, expected_version: uuid.UUID | None = None) -> bool:
        storage_lifecycle.require_storage_writes_enabled()
        if source not in {'upload', 'embedded', 'musicbrainz', 'audiodb', 'generated'}:
            raise ValueError('unsupported resolved cover source')
        snapshot = self.get(track_id)
        if snapshot is None or (expected_version is not None and snapshot.media_version != expected_version):
            return False
        if source != 'upload' and snapshot.cover_source in {'upload', 'user'}:
            return False
        if source not in {'upload', 'embedded'} and snapshot.cover_source == 'embedded':
            return False
        path = None
        if source in {'upload', 'embedded', 'generated'}:
            if not image:
                raise ValueError('cover image is required')
            if source != 'generated' and audio_store.enabled():
                path = storage_lifecycle.upload_bytes(self.user_id, 'track-cover', image)
            values = {'cover_data': None if path else image, 'cover_path': path,
                      'has_cover': source != 'generated', 'cover_url': None}
        else:
            if not url:
                raise ValueError('remote cover URL is required')
            remote = urlsplit(url)
            storage_host = urlsplit(audio_store._settings()[0]).hostname
            if remote.scheme != 'https' or not remote.hostname or (storage_host and remote.hostname == storage_host):
                raise ValueError('Owned storage objects cannot be hidden in remote cover URLs')
            values = {'cover_data': None, 'cover_path': None, 'has_cover': False, 'cover_url': url}
        return self._attach_cover(track_id, snapshot.media_version, cover_source=source, **values) is not None

    def _read_metadata(self, filename, data: BytesLike):
        with tempfile.NamedTemporaryFile(suffix=os.path.splitext(filename)[1],delete=False) as f:path=f.name;f.write(data)
        try:
            return self._read_metadata_path(filename, path)
        finally:
            os.unlink(path)

    def _read_metadata_path(self, filename, path: str):
        title,artist=_parse_filename(filename);album="Unknown Album";duration=0.;cover=make_placeholder_cover(title);has_cover=False
        if MUTAGEN_AVAILABLE:
            try:
                audio=MutagenFile(path,easy=True)
                if audio is None:return None
                duration=float(getattr(getattr(audio,"info",None),"length",0) or 0);tags=getattr(audio,"tags",None) or {}
                title=_clean_title(_tag_text(tags.get("title"), title))
                artist=_tag_text(tags.get("artist"), artist, join_values=True)
                album=_tag_text(tags.get("album"), album)
            except MUTAGEN_ERRORS:return None
            ext = os.path.splitext(filename)[1].lower()
            if ext == ".mp3":
                try:
                    mp3_duration = float(MP3(path).info.length or duration)
                except MUTAGEN_ERRORS:
                    mp3_duration = duration
                duration = mp3_duration
            embedded = _extract_cover(path, ext)
        else:
            # Content validation must fail closed if the required parser is absent.
            return None
        if embedded is not None:
            cover = embedded
            has_cover = True
        return title,artist,album,duration,cover,has_cover
