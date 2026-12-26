"use client";

import LiquidGlass from "@/components/liquid-glass";
import { palette } from "@/lib/design-tokens";

import { createContext, Fragment, memo, useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type {
  FormEvent,
  KeyboardEvent as ReactKeyboardEvent,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
  ReactNode,
  TouchEvent as ReactTouchEvent,
} from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import { apiFetch, expectOk, fetchWithRetry, uploadWithRetry } from "@/lib/api/client";
import type { Account, LibraryState } from "@/lib/api/types";
import LogoutButton from "@/components/auth/logout-button";
import { SESSION_ENDED } from "@/lib/session-events";
import { invalidatePrivateArtworkForTrack } from "@/lib/private-artwork-cache";
import { trackThumbnailUrl } from "@/lib/artwork-url";
import { AudioLease } from "@/lib/audio-lease";
import AccountSettings from "@/components/account-settings";
import ArtistExplorer, { artistNames } from "@/components/artist-explorer";
import LyricsOverlay, { lookupLyrics, parseLyricsText } from "@/components/lyrics-overlay";
import ResilientImage from "@/components/resilient-image";
import { moveQueueEntry } from "@/lib/ui/reorder-queue";
import Modal from "@/components/modal";
import MonthlyRecordPopup, { type MonthlyRecord } from "@/components/monthly-record-popup";
import AppLoadingSkeleton from "@/components/app-loading-skeleton";
import CommandMenu from "@/components/command-menu";
import { useSheetSwipe } from "@/lib/ui/use-sheet-swipe";
import { useUndoableRemovals } from "@/lib/ui/use-undoable-removals";
import { useViewHistory } from "@/lib/ui/use-view-history";
import VisualizerOverlay from "@/components/visualizer-overlay";
import { useLanguage } from "@/lib/i18n";
import { getPlaybackController } from "@/lib/playback-controller";
import { readOfflineValue, writeOfflineValue } from "@/lib/offline-library-cache";
import ConnectClientLifecycle from "@/components/connect-client-lifecycle";
import { sendActiveConnectCommand, useConnectState } from "@/lib/connect-client";
import {
  usePlayerStore,
  type CachedLyrics,
  type LibraryView,
  type PlaylistRecord,
  type TrackRecord,
} from "@/store/player-store";

interface ServerTrack {
  id: string;
  title: string;
  artist: string;
  album: string;
  duration: number;
  has_cover: boolean;
  cover_source?: TrackRecord["coverSource"];
  cover_url: string;
  stream_url: string;
  lease_url?: string | null;
  custom_lyrics?: string | null;
}

interface LibraryMeta {
  favorites: string[];
  playlists: PlaylistRecord[];
}

// Memory only; replay only after /api/me confirms the same account.
let librarySnapshot: { account: Account; tracks: ServerTrack[]; meta: LibraryMeta; etag: string | null; savedAt: number } | null = null;

function recordsFromServer(tracks: ServerTrack[]): TrackRecord[] {
  return tracks.map((track) => ({
    id: track.id,
    title: track.title || "Unknown title",
    artist: track.artist || "Unknown artist",
    album: track.album || "Unknown album",
    duration: track.duration || 0,
    hasCover: track.has_cover,
    coverUrl: coverUrlForTrack(track),
    remoteCoverUrl: coverUrlForTrack(track),
    streamUrl: track.stream_url,
    leaseUrl: track.lease_url,
    coverSource: track.cover_source ?? "unknown",
    favorite: false,
    customLyrics: track.custom_lyrics ?? null,
  }));
}

interface OfflineTrackRecord {
  id: string;
  accountId: string;
  b2Session?: string;
  sealed?: boolean;
  trackId: string;
  title: string;
  artist: string;
  album: string;
  duration: number;
  customLyrics: string | null;
  audio: Blob;
  cover?: Blob | null;
  dateAdded: number;
}

const B2_CACHE_SESSION = "vervfy:b2-cache-session";
const OFFLINE_ACCOUNT = "vervfy:offline-account";

const OFFLINE_DATABASE = "auralis-db";
const OFFLINE_DATABASE_VERSION = 2;
const OFFLINE_STORE = "offlineTracks";
const AUDIO_FILE_ACCEPT = "audio/*,.mp3,.m4a,.wav,.flac,.ogg,.oga,.aac,.opus,.weba";
const AUDIO_FILE_EXTENSION = /\.(mp3|m4a|wav|flac|ogg|oga|aac|opus|weba)$/i;

const AURA_PALETTE = [
  [palette.accent, palette.deep],
  [palette.endpoint, palette.accent],
  [palette.deep, palette.endpoint],
] as const;

function hashCoverSeed(seed: string): number {
  let hash = 0;
  for (let index = 0; index < seed.length; index += 1) {
    hash = (Math.imul(31, hash) + seed.charCodeAt(index)) | 0;
  }
  return Math.abs(hash);
}

interface ListeningPeriodSummary {
  playCount: number;
  listenedSeconds: number;
  topTracks: Array<{ trackId: string; playCount: number }>;
  topArtists: Array<{ artist: string; playCount: number }>;
}

interface ListeningSummary {
  accountId?: string;
  monthlyRecord?: MonthlyRecord | null;
  lastPlayedAt: Record<string, number>;
  month: ListeningPeriodSummary;
  previousMonth?: ListeningPeriodSummary;
  year: ListeningPeriodSummary;
  monthStart: number;
  previousMonthStart?: number;
  yearLabel: string;
  asOf: number;
}

function getPreviousMonthStart(summary: ListeningSummary | null): number | null {
  if (!summary) return null;

  const previousMonth = new Date((summary.previousMonthStart ?? Number.NaN) * 1000);
  if (Number.isFinite(previousMonth.getTime())) {
    return previousMonth.getTime() / 1000;
  }

  const monthStart = new Date(summary.monthStart * 1000);
  if (!Number.isFinite(monthStart.getTime())) return null;
  monthStart.setUTCDate(1);
  monthStart.setUTCMonth(monthStart.getUTCMonth() - 1);
  return monthStart.getTime() / 1000;
}

function generateAura(seed: string): string {
  const hash = hashCoverSeed(seed);
  const [first, second] = AURA_PALETTE[hash % AURA_PALETTE.length];
  const angle = (hash % 360) * (Math.PI / 180);
  const x = Math.round(50 + Math.cos(angle) * 15);
  const y = Math.round(50 + Math.sin(angle) * 15);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 300"><defs><radialGradient id="a" cx="${x}%" cy="${y}%" r="75%"><stop stop-color="${first}"/><stop offset=".5" stop-color="${second}" stop-opacity=".34"/><stop offset="1" stop-color="${palette.background}" stop-opacity="0"/></radialGradient><radialGradient id="b" cx="${100 - x}%" cy="${100 - y}%" r="60%"><stop stop-color="${second}"/><stop offset="1" stop-color="${palette.background}" stop-opacity="0"/></radialGradient></defs><rect width="300" height="300" fill="${palette.surface}"/><rect width="300" height="300" fill="url(#a)" opacity=".9"/><rect width="300" height="300" fill="url(#b)" opacity=".55"/></svg>`;
  return `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

function GeneratedAura({ seed, className = "" }: { seed: string; className?: string }) {
  const hash = hashCoverSeed(seed);
  const id = `aura-${useId().replace(/:/g, "")}`;
  const [first, second] = AURA_PALETTE[hash % AURA_PALETTE.length];
  const angle = (hash % 360) * (Math.PI / 180);
  const x = Math.round(50 + Math.cos(angle) * 15);
  const y = Math.round(50 + Math.sin(angle) * 15);
  return (
    <svg className={`generated-aura ${className}`} viewBox="0 0 300 300" aria-hidden="true">
      <defs>
        <radialGradient id={`${id}-a`} cx={`${x}%`} cy={`${y}%`} r="75%">
          <stop stopColor={first} />
          <stop offset=".5" stopColor={second} stopOpacity=".34" />
          <stop offset="1" stopColor={palette.background} stopOpacity="0" />
        </radialGradient>
        <radialGradient id={`${id}-b`} cx={`${100 - x}%`} cy={`${100 - y}%`} r="60%">
          <stop stopColor={second} />
          <stop offset="1" stopColor={palette.background} stopOpacity="0" />
        </radialGradient>
      </defs>
      <rect width="300" height="300" fill={palette.surface} />
      <rect className="generated-aura-first" width="300" height="300" fill={`url(#${id}-a)`} opacity=".9" />
      <rect className="generated-aura-second" width="300" height="300" fill={`url(#${id}-b)`} opacity=".55" />
    </svg>
  );
}

const FALLBACK_ART = generateAura("Unknown song");
const ArtworkAccountContext = createContext<string | null>(null);

function coverUrlForTrack(
  track: Pick<ServerTrack, "artist" | "album" | "title" | "cover_url" | "cover_source" | "has_cover">,
): string {
  const source = track.cover_source ?? "unknown";
  const hasGeneratedCover = ["generated", "placeholder", "unknown"].includes(source);
  if (!track.has_cover && hasGeneratedCover) {
    return generateAura(`${track.artist}|${track.album}|${track.title}`);
  }
  return track.cover_url || generateAura(`${track.artist}|${track.album}|${track.title}`);
}

function normalizeMeta(value: LibraryState): LibraryMeta {
  return {
    favorites: [...new Set(value.favorites.filter((id) => typeof id === "string"))].sort(),
    playlists: value.playlists.map((playlist) => ({
      id: playlist.id,
      name: playlist.name,
      trackIds: [...new Set(playlist.trackIds)],
      lastPlayedAt: typeof playlist.lastPlayedAt === "number" ? playlist.lastPlayedAt : null,
    })),
  };
}

function activePreviewLine(lines: NonNullable<CachedLyrics["lines"]>, timeMs: number): number {
  let low = 0;
  let high = lines.length - 1;
  let active = -1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    if (lines[middle].time <= timeMs) {
      active = middle;
      low = middle + 1;
    } else {
      high = middle - 1;
    }
  }
  return active;
}

const TrackImage = memo(function TrackImage({
  track,
  className = "",
  thumbnail = false,
}: {
  track: TrackRecord;
  className?: string;
  thumbnail?: boolean;
}) {
  const accountId = useContext(ArtworkAccountContext);
  if (
    !track.hasCover &&
    ["generated", "placeholder", "unknown"].includes(track.coverSource ?? "unknown")
  ) {
    return (
      <GeneratedAura
        seed={`${track.artist}|${track.album}|${track.title}`}
        className={className}
      />
    );
  }
  const fallback = generateAura(`${track.artist}|${track.album}|${track.title}`);
  const coverUrl = track.coverUrl || fallback;
  const src = thumbnail ? trackThumbnailUrl(coverUrl, 128) : coverUrl;
  return <ResilientImage key={`${accountId ?? "anonymous"}:${track.id}:${src}`} src={src} fallbackSrc={fallback} cacheAccountId={accountId} className={className} />;
});

function ListeningRecapCard({
  title,
  period,
  summary,
  tracksById,
  onPlay,
  showHeading = true,
}: {
  title: string;
  period: string;
  summary: ListeningPeriodSummary;
  tracksById: Map<string, TrackRecord>;
  onPlay: (track: TrackRecord) => void;
  showHeading?: boolean;
}) {
  const { language, t } = useLanguage();
  const numberFormat = useMemo(() => new Intl.NumberFormat(language), [language]);
  const maxTrackPlayCount = Math.max(
    0,
    ...summary.topTracks.map((item) => item.playCount),
  );
  const topTracks = summary.topTracks.flatMap((item) => {
    const track = tracksById.get(item.trackId);
    return track ? [{ item, track }] : [];
  });
  const yearlyHighlights = !showHeading ? (() => {
    const minutes = Math.round(
      (Number.isFinite(summary.listenedSeconds)
        ? Math.max(0, summary.listenedSeconds)
        : 0) / 60,
    );
    const format = new Intl.NumberFormat(language);
    return (
      <section className="wrapped-highlights" aria-label={t("Your year in music")}>
        <div className="wrapped-hero">
          {topTracks[0] ? <TrackImage track={topTracks[0].track} className="wrapped-hero-art" /> : <GeneratedAura seed="wrapped" className="wrapped-hero-art" />}
          <div className="wrapped-hero-shade" />
          <div className="wrapped-hero-copy">
            <span>{t("YOUR YEAR IN MUSIC")}</span>
            <h3>{topTracks[0]?.track.title ?? t("Your soundtrack")}</h3>
            <p>{topTracks[0]?.track.artist ?? t("Start listening to build your Wrapped")}</p>
            {topTracks[0] ? <div className="wrapped-hero-stats"><strong>{format.format(topTracks[0].item.playCount)}×</strong><span>{t("times listened")}</span><i>·</i><strong>{format.format(Math.max(0, topTracks[0].item.playCount - 1))}</strong><span>{t("repeats")}</span></div> : null}
          </div>
          <span className="wrapped-year-mark">{period}</span>
        </div>
        <div className="wrapped-stat-grid">
          <article><span>{t("LISTENING TIME")}</span><strong>{format.format(minutes)}</strong><small>{t("minutes")}</small></article>
          <article><span>{t("FAVOURITE ARTIST")}</span><strong>{summary.topArtists[0]?.artist ?? "—"}</strong><small>{summary.topArtists[0] ? `${format.format(summary.topArtists[0].playCount)} ${t("plays")}` : t("Not enough listening yet")}</small></article>
        </div>
      </section>
    );
  })() : null;
  const artistArtwork = new Map<string, TrackRecord>();
  for (const { track } of topTracks) {
    const key = track.artist.trim().toLocaleLowerCase();
    if (track.hasCover && track.coverUrl && !artistArtwork.has(key)) {
      artistArtwork.set(key, track);
    }
  }
  for (const track of tracksById.values()) {
    const key = track.artist.trim().toLocaleLowerCase();
    if (track.hasCover && track.coverUrl && !artistArtwork.has(key)) {
      artistArtwork.set(key, track);
    }
  }
  return (
    <section className="recap-period">
      {yearlyHighlights}
      {showHeading ? (
        <div className="recap-period-heading">
          <div>
            <span className="recap-period-label">{period}</span>
            <h2>{title}</h2>
          </div>
          <p className="recap-period-total">
            <strong>{numberFormat.format(summary.playCount)}</strong> {t("plays")}
          </p>
        </div>
      ) : (
        <p className="recap-period-total yearly-recap-total">
          <strong>{numberFormat.format(summary.playCount)}</strong> {t("plays")}
        </p>
      )}
      {topTracks.length ? (
        <div className="recap-top-tracks">
          <h3 className="recap-track-label">
            {t("Top {count} tracks").replace(
              "{count}",
              numberFormat.format(topTracks.length),
            )}
          </h3>
          {topTracks.map(({ item, track }, index) => {
            return (
              <button
                className="recap-track"
                key={item.trackId}
                type="button"
                onClick={() => onPlay(track)}
                aria-label={`${t("Play")} ${track.title}, ${numberFormat.format(item.playCount)} ${t("plays")}`}
              >
                <span className="recap-rank">{index + 1}</span>
                <TrackImage track={track} className="recap-art" thumbnail />
                <span className="recap-track-copy">
                  <strong>{track.title}</strong>
                  <small>{track.artist}</small>
                </span>
                <span className="recap-play-count">
                  <span>{numberFormat.format(item.playCount)}×</span>
                  <span className="recap-play-bar" aria-hidden="true">
                    <span
                      style={{
                        width: maxTrackPlayCount
                          ? `${(Math.max(0, item.playCount) / maxTrackPlayCount) * 100}%`
                          : "0%",
                      }}
                    />
                  </span>
                </span>
              </button>
            );
          })}
        </div>
      ) : (
        <p className="recap-empty">{t("No qualifying listens in this period yet.")}</p>
      )}
      {summary.topArtists.length ? (
        <div className="recap-artists">
          <h3>{t("Top artists")}</h3>
          <ul className="recap-artist-list" aria-label={t("Top artists")}>
            {summary.topArtists.slice(0, 3).map((artist, index) => {
              const artwork = artistArtwork.get(
                artist.artist.trim().toLocaleLowerCase(),
              );
              return (
                <li className="recap-artist-row" key={artist.artist}>
                  <span className="recap-artist-rank" aria-hidden="true">
                    {index + 1}
                  </span>
                  <span className="recap-artist-avatar" aria-hidden="true">
                    {artwork ? (
                      <TrackImage
                        track={artwork}
                        className="recap-artist-cover"
                        thumbnail
                      />
                    ) : (
                      <span>{artist.artist.trim().slice(0, 1).toLocaleUpperCase()}</span>
                    )}
                  </span>
                  <span className="recap-artist-copy">
                    <span className="recap-artist-name">{artist.artist}</span>
                    <span className="recap-artist-count">
                      {numberFormat.format(artist.playCount)} {t("plays")}
                    </span>
                  </span>
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}
    </section>
  );
}

function PlaybackSeek({
  audioElement,
  duration,
  onSeek,
  onResume,
  className = "",
  variant,
  currentTime: controlledTime,
  isPlaying = false,
  trackId,
}: {
  audioElement: HTMLAudioElement | null;
  duration: number;
  onSeek: (time: number) => void;
  onResume: () => void;
  className?: string;
  variant: "mobile" | "player";
  currentTime?: number;
  isPlaying?: boolean;
  trackId?: string;
}) {
  const { t } = useLanguage();
  const [audioTime, setAudioTime] = useState(0);
  const [remoteTime, setRemoteTime] = useState(controlledTime ?? 0);
  const remoteClockRef = useRef({ trackId: trackId ?? "", position: 0, updatedAt: 0, isPlaying: false });
  const [scrubbingTime, setScrubbingTime] = useState<number | null>(null);
  const dragRef = useRef<{ pointerId: number } | null>(null);

  useEffect(() => {
    if (!audioElement) return;
    const update = () => setAudioTime(audioElement.currentTime || 0);
    audioElement.addEventListener("timeupdate", update);
    audioElement.addEventListener("loadedmetadata", update);
    audioElement.addEventListener("durationchange", update);
    audioElement.addEventListener("seeked", update);
    update();
    return () => {
      audioElement.removeEventListener("timeupdate", update);
      audioElement.removeEventListener("loadedmetadata", update);
      audioElement.removeEventListener("durationchange", update);
      audioElement.removeEventListener("seeked", update);
    };
  }, [audioElement]);

  useEffect(() => {
    if (controlledTime === undefined) return;
    const now = performance.now();
    const previous = remoteClockRef.current;
    const sameTrack = previous.trackId === (trackId ?? "");
    const estimated = sameTrack && previous.updatedAt
      ? previous.position + (previous.isPlaying ? (now - previous.updatedAt) / 1000 : 0)
      : controlledTime;
    const drift = controlledTime - estimated;
    // Preserve the interpolated clock across normal Connect snapshots. Larger
    // jumps represent a seek, a track change, or a corrected server position.
    const anchor = sameTrack && Math.abs(drift) < 5 ? estimated : controlledTime;
    remoteClockRef.current = { trackId: trackId ?? "", position: anchor, updatedAt: now, isPlaying };
    setRemoteTime(anchor);
    if (!isPlaying) return;
    const interval = window.setInterval(() => {
      const updatedAt = performance.now();
      const clock = remoteClockRef.current;
      const position = Math.min(duration || Number.POSITIVE_INFINITY,
        clock.position + (clock.isPlaying ? (updatedAt - clock.updatedAt) / 1000 : 0));
      remoteClockRef.current = { ...clock, position, updatedAt };
      setRemoteTime(position);
    }, 50);
    return () => window.clearInterval(interval);
  }, [controlledTime, duration, isPlaying, trackId]);

  const displayedTime = scrubbingTime ?? (
    controlledTime === undefined ? audioTime : remoteTime
  );
  const progress = duration ? Math.max(0, Math.min(100, (displayedTime / duration) * 100)) : 0;
  function timeAtPosition(clientX: number, element: HTMLDivElement): number {
    const bounds = element.getBoundingClientRect();
    const ratio = bounds.width
      ? Math.max(0, Math.min(1, (clientX - bounds.left) / bounds.width))
      : 0;
    return ratio * duration;
  }
  function beginSeek(event: ReactPointerEvent<HTMLDivElement>) {
    const localAudio = controlledTime === undefined ? audioElement : null;
    if ((!localAudio && controlledTime === undefined) || !duration || !event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    dragRef.current = { pointerId: event.pointerId };
    event.currentTarget.setPointerCapture(event.pointerId);
    setScrubbingTime(timeAtPosition(event.clientX, event.currentTarget));
  }
  function continueSeek(event: ReactPointerEvent<HTMLDivElement>) {
    if (dragRef.current?.pointerId !== event.pointerId) return;
    setScrubbingTime(timeAtPosition(event.clientX, event.currentTarget));
  }
  function commitSeek(position: number) {
    if (controlledTime !== undefined) {
      const now = performance.now();
      remoteClockRef.current = { trackId: trackId ?? "", position, updatedAt: now, isPlaying };
      setRemoteTime(position);
    }
    onSeek(position);
  }
  function finishSeek(event: ReactPointerEvent<HTMLDivElement>) {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    commitSeek(timeAtPosition(event.clientX, event.currentTarget));
    dragRef.current = null;
    setScrubbingTime(null);
  }
  function cancelSeek(event: ReactPointerEvent<HTMLDivElement>) {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    dragRef.current = null;
    setScrubbingTime(null);
    if (controlledTime !== undefined) setRemoteTime(remoteClockRef.current.position);
  }
  const seekBar = (
    <div
      className={`seek${variant === "mobile" ? " mobile-seek" : ""}`}
      role="slider"
      tabIndex={duration ? 0 : -1}
      aria-label={t("Track progress")}
      aria-valuemin={0}
      aria-valuemax={duration}
      aria-valuenow={displayedTime}
      aria-valuetext={`${formatTime(displayedTime)} of ${formatTime(duration)}`}
      onPointerDown={beginSeek}
      onPointerMove={continueSeek}
      onPointerUp={finishSeek}
      onPointerCancel={cancelSeek}
      onKeyDown={(event: ReactKeyboardEvent<HTMLDivElement>) => {
        if (!duration) return;
        const offsets: Record<string, number> = {
          ArrowRight: 5,
          ArrowLeft: -5,
          Home: -duration,
          End: duration,
        };
        const offset = offsets[event.key];
        if (offset === undefined) return;
        event.preventDefault();
        commitSeek(Math.max(0, Math.min(duration, displayedTime + offset)));
      }}
    >
      <div className="seek-track">
        <div className="seek-fill" style={{ width: `${progress}%` }} />
      </div>
      <div className="seek-thumb" style={{ left: `${progress}%` }} />
    </div>
  );

  if (variant === "mobile") {
    return (
      <div className="mobile-seek-row">
        {seekBar}
        <div className="mobile-times">
          <span>{formatTime(displayedTime)}</span>
          <span>{formatTime(duration)}</span>
        </div>
      </div>
    );
  }
  return (
    <div className={`seek-row${className ? ` ${className}` : ""}`}>
      <span className="time">{formatTime(displayedTime)}</span>
      {seekBar}
      <span className="time right">{formatTime(duration)}</span>
    </div>
  );
}

function parseLegacyMeta(value: unknown): LibraryMeta | null {
  let parsed = value;
  if (typeof parsed === "string") {
    try {
      parsed = JSON.parse(parsed) as unknown;
    } catch {
      return null;
    }
  }
  if (typeof parsed !== "object" || parsed === null) return null;
  const record = parsed as Record<string, unknown>;
  const favorites = Array.isArray(record.favorites)
    ? record.favorites.filter((id): id is string => typeof id === "string")
    : [];
  const playlists = Array.isArray(record.playlists)
    ? record.playlists.flatMap((value) => {
        if (typeof value !== "object" || value === null) return [];
        const playlist = value as Record<string, unknown>;
        if (typeof playlist.id !== "string" || typeof playlist.name !== "string") return [];
        const rawTrackIds = Array.isArray(playlist.trackIds)
          ? playlist.trackIds
          : Array.isArray(playlist.fingerprints)
            ? playlist.fingerprints
            : [];
        return [{
          id: playlist.id,
          name: playlist.name,
          trackIds: [...new Set(rawTrackIds.filter((id): id is string => typeof id === "string"))],
        }];
      })
    : [];
  return {
    favorites: [...new Set(favorites)].sort(),
    playlists,
  };
}

async function readLegacyMeta(): Promise<LibraryMeta | null> {
  if (typeof indexedDB === "undefined") return null;
  return new Promise((resolve) => {
    let settled = false;
    let database: IDBDatabase | null = null;
    const finish = (result: LibraryMeta | null) => {
      if (settled) return;
      settled = true;
      database?.close();
      resolve(result);
    };

    const request = indexedDB.open("auralis-db", 2);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains("kv")) db.createObjectStore("kv");
      if (!db.objectStoreNames.contains("handles")) db.createObjectStore("handles");
      if (!db.objectStoreNames.contains("offlineTracks")) {
        db.createObjectStore("offlineTracks", { keyPath: "id" });
      }
    };
    request.onerror = () => finish(null);
    request.onblocked = () => finish(null);
    request.onsuccess = () => {
      database = request.result;
      if (!database.objectStoreNames.contains("kv")) {
        finish(null);
        return;
      }
      const transaction = database.transaction("kv", "readonly");
      const valueRequest = transaction.objectStore("kv").get("auralis:library");
      valueRequest.onsuccess = () => finish(parseLegacyMeta(valueRequest.result));
      valueRequest.onerror = () => finish(null);
      transaction.onerror = () => finish(null);
    };
  });
}

function openOfflineDatabase(): Promise<IDBDatabase> {
  if (typeof indexedDB === "undefined") {
    return Promise.reject(new Error("Offline storage is not available in this browser."));
  }
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(OFFLINE_DATABASE, OFFLINE_DATABASE_VERSION);
    request.onupgradeneeded = () => {
      const database = request.result;
      if (!database.objectStoreNames.contains("kv")) database.createObjectStore("kv");
      if (!database.objectStoreNames.contains("handles")) database.createObjectStore("handles");
      if (!database.objectStoreNames.contains(OFFLINE_STORE)) {
        database.createObjectStore(OFFLINE_STORE, { keyPath: "id" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Could not open offline storage."));
    request.onblocked = () => reject(new Error("Offline storage is busy in another browser tab."));
  });
}

// Only the session identifier is stored beside ciphertext. Logout drops the key in all tabs.
async function transformOfflineBlob(blob: Blob, record: OfflineTrackRecord, field: string, decrypt: boolean): Promise<Blob> {
  const secret = localStorage.getItem(B2_CACHE_SESSION);
  if (!secret || secret.split(".")[0] !== record.b2Session) throw new Error("Offline session ended");
  const key = await crypto.subtle.importKey("raw", Uint8Array.from(atob(secret.split(".")[1]), c => c.charCodeAt(0)),
    "AES-GCM", false, ["encrypt", "decrypt"]);
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const iv = decrypt ? bytes.slice(0, 12) : crypto.getRandomValues(new Uint8Array(12));
  const params = { name: "AES-GCM", iv, additionalData: new TextEncoder().encode(JSON.stringify([record.accountId, record.trackId, field])) };
  if (decrypt) return new Blob([await crypto.subtle.decrypt(params, key, bytes.subarray(12))], { type: blob.type });
  return new Blob([iv, await crypto.subtle.encrypt(params, key, bytes)], { type: blob.type });
}

async function transformOfflineRecord(record: OfflineTrackRecord, decrypt: boolean): Promise<OfflineTrackRecord> {
  if (!record.b2Session) return record;
  const audio = await transformOfflineBlob(record.audio, record, "audio", decrypt);
  const cover = record.cover && await transformOfflineBlob(record.cover, record, "cover", decrypt);
  return { ...record, audio, cover, sealed: !decrypt };
}

async function readOfflineTracks(accountId: string): Promise<OfflineTrackRecord[]> {
  const database = await openOfflineDatabase();
  const records = await new Promise<OfflineTrackRecord[]>((resolve, reject) => {
    const transaction = database.transaction(OFFLINE_STORE, "readonly");
    const request = transaction.objectStore(OFFLINE_STORE).getAll(IDBKeyRange.bound(accountId + ":", accountId + ";", false, true));
    request.onsuccess = () => {
      resolve(
        (request.result as OfflineTrackRecord[]).filter(
          (record) =>
            record.accountId === accountId &&
            (!record.b2Session || record.sealed && record.b2Session === localStorage.getItem(B2_CACHE_SESSION)?.split(".")[0]) &&
            typeof record.trackId === "string" &&
            record.audio instanceof Blob,
        ),
      );
    };
    request.onerror = () => reject(request.error ?? new Error("Could not read offline tracks."));
    transaction.oncomplete = () => database.close();
    transaction.onabort = () => {
      database.close();
      reject(transaction.error ?? new Error("Could not read offline tracks."));
    };
  });
  return Promise.all(records.map(record => transformOfflineRecord(record, true)));
}

async function writeOfflineTrack(record: OfflineTrackRecord): Promise<void> {
  record = await transformOfflineRecord(record, false);
  const database = await openOfflineDatabase();
  if (record.b2Session && record.b2Session !== localStorage.getItem(B2_CACHE_SESSION)?.split(".")[0]) {
    database.close();
    throw new Error("Session ended");
  }
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(OFFLINE_STORE, "readwrite");
    transaction.objectStore(OFFLINE_STORE).put(record);
    transaction.oncomplete = () => {
      database.close();
      resolve();
    };
    transaction.onerror = () => reject(transaction.error ?? new Error("Could not save the offline track."));
    transaction.onabort = () => {
      database.close();
      reject(transaction.error ?? new Error("Could not save the offline track."));
    };
  });
}

async function deleteOfflineTrack(accountId: string, trackId: string): Promise<void> {
  const database = await openOfflineDatabase();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(OFFLINE_STORE, "readwrite");
    transaction.objectStore(OFFLINE_STORE).delete(`${accountId}:${trackId}`);
    transaction.oncomplete = () => {
      database.close();
      resolve();
    };
    transaction.onerror = () => reject(transaction.error ?? new Error("Could not remove the offline track."));
    transaction.onabort = () => {
      database.close();
      reject(transaction.error ?? new Error("Could not remove the offline track."));
    };
  });
}

function sameMeta(left: LibraryMeta, right: LibraryMeta): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function mergeUnsavedMeta(
  remote: LibraryMeta,
  baseline: LibraryMeta,
  local: LibraryMeta,
): LibraryMeta {
  const mergedFavorites = new Set(remote.favorites);
  const baselineFavorites = new Set(baseline.favorites);
  const localFavorites = new Set(local.favorites);
  for (const id of new Set([...baselineFavorites, ...localFavorites])) {
    if (baselineFavorites.has(id) === localFavorites.has(id)) continue;
    if (localFavorites.has(id)) mergedFavorites.add(id);
    else mergedFavorites.delete(id);
  }

  const baselinePlaylists = new Map(baseline.playlists.map((item) => [item.id, item]));
  const localPlaylists = new Map(local.playlists.map((item) => [item.id, item]));
  const mergedPlaylists = new Map(remote.playlists.map((item) => [item.id, item]));
  for (const id of new Set([...baselinePlaylists.keys(), ...localPlaylists.keys()])) {
    if (
      JSON.stringify(baselinePlaylists.get(id)) ===
      JSON.stringify(localPlaylists.get(id))
    ) {
      continue;
    }
    const localPlaylist = localPlaylists.get(id);
    if (localPlaylist) mergedPlaylists.set(id, localPlaylist);
    else mergedPlaylists.delete(id);
  }

  return {
    favorites: [...mergedFavorites].sort(),
    playlists: [...mergedPlaylists.values()],
  };
}

function formatTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) seconds = 0;
  return `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
}

function seekAudio(audio: HTMLAudioElement | null, offset: number): void {
  if (!audio || !Number.isFinite(offset)) return;
  const target = audio.currentTime + offset;
  const controller = getPlaybackController();
  if (controller) controller.seekTo(target);
  else {
    const duration = Number.isFinite(audio.duration) ? audio.duration : Infinity;
    audio.currentTime = Math.max(0, Math.min(duration, target));
  }
}

function viewName(view: LibraryView, playlists: PlaylistRecord[]): string {
  if (view === "library") return "Library";
  if (view === "offline") return "Offline";
  if (view === "favorites") return "Favorites";
  if (view === "playlists") return "Playlists";
  if (view === "recap") return "Recap";
  if (view === "artists") return "Artists";
  if (view === "account") return "Account";
  if (view.startsWith("artist:")) return decodeURIComponent(view.slice("artist:".length));
  return playlists.find((playlist) => `playlist:${playlist.id}` === view)?.name ?? "Playlist";
}


function getMetaFromStore(): LibraryMeta {
  const state = usePlayerStore.getState();
  return {
    favorites: state.tracks.filter((track) => track.favorite).map((track) => track.id).sort(),
    playlists: state.playlists.map((playlist) => ({
      ...playlist,
      trackIds: [...playlist.trackIds],
    })),
  };
}

type IconName = "library" | "playlists" | "heart" | "logout" | "search" | "play" | "pause" | "prev" | "next" | "shuffle" | "repeat" | "queue" | "plus" | "close" | "list" | "grid" | "more" | "artist" | "offline" | "account" | "help" | "import" | "volume" | "volume-muted" | "lyrics" | "visualizer" | "info" | "drag" | "timer" | "clock";

function Icon({ name }: { name: IconName }) {
  const paths: Record<IconName, ReactNode> = {
    library: <><rect x="3.5" y="3.5" width="7" height="7" rx="2"/><rect x="13.5" y="3.5" width="7" height="7" rx="2"/><rect x="3.5" y="13.5" width="7" height="7" rx="2"/><rect x="13.5" y="13.5" width="7" height="7" rx="2"/></>,
    playlists: <><path d="M4 7h12M4 12h12M4 17h8"/><path d="M18 8v8.2"/><circle cx="18" cy="17.5" r="1.8"/></>,
    heart: <path d="M12 20s-7-4.35-9.4-8.9C.8 7.5 3.1 4.2 6.6 4.2c1.9 0 3.3 1.05 4.4 2.55 1.1-1.5 2.5-2.55 4.4-2.55 3.5 0 5.8 3.3 4 6.9C17 15.65 12 20 12 20Z"/>,
    logout: <><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5M21 12H9"/></>,
    search: <><circle cx="11" cy="11" r="6.5"/><path d="m20 20-3.8-3.8"/></>,
    play: <path d="M8 5v14l11-7z" fill="currentColor" stroke="none"/>,
    pause: <><path d="M8 6h3v12H8zM15 6h3v12h-3z" fill="currentColor" stroke="none"/></>,
    prev: <path d="M6.5 6.5h2.2v11H6.5zM19.5 6.8 9.8 12l9.7 5.2z" fill="currentColor" stroke="none"/>,
    next: <path d="M15.3 6.5h2.2v11h-2.2zM4.5 6.8 14.2 12l-9.7 5.2z" fill="currentColor" stroke="none"/>,
    shuffle: <><path d="M3 6.5h3.2l7.2 11H21M17.5 4.5 21 6.5l-3.5 2M3 17.5h3.2l3.2-4.9M17.5 19.5 21 17.5l-3.5-2"/></>,
    repeat: <><path d="m17 3.5 3.5 3.5-3.5 3.5M4 11.5V9.2a3.7 3.7 0 0 1 3.7-3.7h12.8M7 20.5 3.5 17 7 13.5M20 12.5v2.3a3.7 3.7 0 0 1-3.7 3.7H3.5"/></>,
    queue: <><path d="M4.5 7h15M4.5 12h9.5M4.5 17h9.5"/></>,
    plus: <><path d="M12 5v14M5 12h14"/></>,
    close: <><path d="m7 7 10 10M17 7 7 17"/></>,
    list: <><path d="M4.5 7h15M4.5 12h15M4.5 17h15"/></>,
    grid: <><rect x="3.5" y="3.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.8"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.8"/></>,
    more: <><circle cx="5" cy="12" r="1.4" fill="currentColor"/><circle cx="12" cy="12" r="1.4" fill="currentColor"/><circle cx="19" cy="12" r="1.4" fill="currentColor"/></>,
    artist: <><circle cx="12" cy="8" r="3.2"/><path d="M5.5 19.2c0-3.2 2.9-5.5 6.5-5.5s6.5 2.3 6.5 5.5"/><circle cx="18.2" cy="9.2" r="2.1"/><path d="M19.5 19.2c0-2.1-1.3-3.8-3.2-4.6"/></>,
    offline: <><path d="M12 4v11"/><path d="m8 11 4 4 4-4M5 20h14"/></>,
    account: <><circle cx="12" cy="8" r="3.4"/><path d="M5 20c0-3.6 3.1-6.2 7-6.2s7 2.6 7 6.2"/></>,
    help: <><circle cx="12" cy="12" r="8.25"/><path d="M9.6 9.4a2.4 2.4 0 1 1 3.1 2.25c-.85.35-1.2.8-1.2 1.7"/><circle cx="12" cy="16.6" r=".7" fill="currentColor" stroke="none"/></>,
    import: <><path d="M12 4v11"/><path d="m8.5 11.5 3.5 3.5 3.5-3.5M5 18.5h14"/></>,
    volume: <><path d="M4 10v4h3l4 3V7l-4 3H4Z"/><path d="M15 9a5 5 0 0 1 0 6M17.5 6.5a8.5 8.5 0 0 1 0 11"/></>,
    "volume-muted": <><path d="M4 10v4h3l4 3V7l-4 3H4Z"/><path d="m16 9 5 6m0-6-5 6"/></>,
    lyrics: <><path d="M6 3.75h8l4 4V20.25H6z"/><path d="M14 3.75v4h4M9 12h6M9 15.5h6"/></>,
    visualizer: <><path d="M5 14v5M5 5v5M12 10v9M12 5v2M19 15v4M19 5v7"/><path d="M3 10h4M10 7h4M17 12h4"/></>,
    info: <><circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 8h.01"/></>,
    drag: <><circle cx="9" cy="5" r="1" fill="currentColor" stroke="none"/><circle cx="15" cy="5" r="1" fill="currentColor" stroke="none"/><circle cx="9" cy="12" r="1" fill="currentColor" stroke="none"/><circle cx="15" cy="12" r="1" fill="currentColor" stroke="none"/><circle cx="9" cy="19" r="1" fill="currentColor" stroke="none"/><circle cx="15" cy="19" r="1" fill="currentColor" stroke="none"/></>,
    timer: <><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.5 1.5M9 2h6M12 5V2"/></>,
    clock: <><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></>,
  };

  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {paths[name]}
    </svg>
  );
}

interface TrackMenuPortalProps {
  onClose: () => void;
  track: TrackRecord;
  anchor: HTMLButtonElement;
  view: LibraryView;
  playlists: PlaylistRecord[];
  offlinePendingId: string | null;
  expandedPlayerOpen: boolean;
  onPlayNext: () => void;
  onAddToQueue: () => void;
  onAddToPlaylist: () => void;
  onToggleOffline: () => void;
  onToggleFavorite: () => void;
  onViewArtist: (name: string) => void;
  onOpenSleepTimer: () => void;
  onShare: () => void;
  onRemoveFromPlaylist?: () => void;
  onAddOrChangeCover: () => void;
  onRetryCover: () => void;
  onCoverInfo: () => void;
  onEditDetails: () => void;
  onRemove: () => void;
}

function TrackMenuPortal({
  onClose,
  track,
  anchor,
  view,
  playlists,
  offlinePendingId,
  expandedPlayerOpen,
  onPlayNext,
  onAddToQueue,
  onAddToPlaylist,
  onToggleOffline,
  onToggleFavorite,
  onViewArtist,
  onOpenSleepTimer,
  onShare,
  onRemoveFromPlaylist,
  onAddOrChangeCover,
  onRetryCover,
  onCoverInfo,
  onEditDetails,
  onRemove,
}: TrackMenuPortalProps) {
  const { t } = useLanguage();
  const menuRef = useRef<HTMLDivElement>(null);
  const playlistId = view.startsWith("playlist:") ? view.slice("playlist:".length) : null;
  const playlist = playlists.find((item) => item.id === playlistId);
  const inPlaylist = playlist?.trackIds.includes(track.id) ?? false;
  const hasPlaceholderCover = ["placeholder", "unknown", "generated"].includes(track.coverSource ?? "unknown");

  useLayoutEffect(() => {
    const menu = menuRef.current;
    if (!menu) return;
    const reposition = () => {
      if (!anchor.isConnected) return;
      const anchorRect = anchor.getBoundingClientRect();
      const viewportWidth = window.innerWidth;
      const viewportHeight = window.innerHeight;
      const menuWidth = menu.offsetWidth;
      const menuHeight = menu.offsetHeight;
      const below = anchorRect.bottom + 6;
      const above = anchorRect.top - menuHeight - 6;
      const top =
        below + menuHeight <= viewportHeight - 8
          ? below
          : above >= 8
            ? above
            : Math.max(8, Math.min(below, viewportHeight - menuHeight - 8));
      const left = Math.max(
        8,
        Math.min(anchorRect.right - menuWidth, viewportWidth - menuWidth - 8),
      );
      menu.style.top = `${top}px`;
      menu.style.left = `${left}px`;
      menu.style.setProperty("--menu-origin", `${Math.max(0, Math.min(menuWidth, anchorRect.left + anchorRect.width / 2 - left))}px ${top >= anchorRect.bottom ? "top" : "bottom"}`);
      menu.style.maxHeight = `${Math.max(120, viewportHeight - 16)}px`;
    };
    reposition();
    const items = [...menu.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]')];
    items.forEach((item) => { item.tabIndex = -1; });
    const first = items.find((item) => !item.disabled);
    if (first) { first.tabIndex = 0; first.focus(); }
    window.addEventListener("resize", reposition);
    window.addEventListener("scroll", reposition, true);
    return () => {
      window.removeEventListener("resize", reposition);
      window.removeEventListener("scroll", reposition, true);
    };
  }, [anchor]);

  return createPortal(
    <div
      ref={menuRef}
      className="menu track-context-menu"
      onClickCapture={() => anchor.focus()}
      onFocusCapture={(event) => {
        const target = event.target as EventTarget;
        menuRef.current?.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]').forEach((item) => { item.tabIndex = item === target ? 0 : -1; });
      }}
      role="menu"
      aria-label={`${t("Options for")} ${track.title}`}
      style={{ top: 8, left: 8 }}
      onClick={(event) => event.stopPropagation()}
      onKeyDown={(event) => {
        const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]:not(:disabled)')];
        const index = items.indexOf(document.activeElement as HTMLButtonElement);
        event.stopPropagation();
        if (event.key === "Escape" || event.key === "Tab") {
          if (event.key === "Escape") event.preventDefault();
          anchor.focus();
          onClose();
          return;
        }
        let next: number;
        if (event.key === "ArrowDown") next = (index + 1) % items.length;
        else if (event.key === "ArrowUp") next = (index - 1 + items.length) % items.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = items.length - 1;
        else return;
        event.preventDefault();
        items[next]?.focus();
      }}
    >
      <button className="menu-item" role="menuitem" type="button" onClick={onPlayNext}>{t("Play next")}</button>
      <button className="menu-item" role="menuitem" type="button" onClick={onAddToQueue}>{t("Add to queue")}</button>
      <button className="menu-item" role="menuitem" type="button" onClick={onAddToPlaylist}>{t("Add to playlist")}</button>
      <button
        className="menu-item"
        role="menuitem"
        type="button"
        disabled={offlinePendingId !== null}
        onClick={onToggleOffline}
      >
        {offlinePendingId === track.id
          ? t("Saving offline…")
          : track.offlineUrl
            ? t("Remove offline download")
            : t("Download for offline")}
      </button>
      <button
        className="menu-item"
        role="menuitemcheckbox"
        type="button"
        aria-checked={track.favorite}
        onClick={onToggleFavorite}
      >
        {track.favorite ? t("Remove from liked songs") : t("Save to liked songs")}
      </button>
      {artistNames(track).map((name) => (
        <button
          className="menu-item"
          role="menuitem"
          type="button"
          key={name}
          onClick={() => onViewArtist(name)}
        >
          View artist: {name}
        </button>
      ))}
      {expandedPlayerOpen ? (
        <button
          className="menu-item"
          role="menuitem"
          type="button"
          aria-haspopup="dialog"
          onClick={onOpenSleepTimer}
        >
          {t("Sleep timer")}
        </button>
      ) : null}
      <button className="menu-item" role="menuitem" type="button" onClick={onShare}>{t("Share song")}</button>
      {inPlaylist && playlist ? (
        <button className="menu-item" role="menuitem" type="button" onClick={onRemoveFromPlaylist}>
          {t("Remove from this playlist")}
        </button>
      ) : null}
      <div className="menu-sep" />
      <button className={`menu-item${hasPlaceholderCover ? " cover-menu-item" : ""}`} role="menuitem" type="button" onClick={onAddOrChangeCover}>
        <span>{t(hasPlaceholderCover ? "Add cover" : "Change cover")}</span>
        {hasPlaceholderCover ? <small>{t("Generated placeholder")}</small> : null}
      </button>
      {track.coverSource !== "upload" && track.coverSource !== "user" ? (
        <button className="menu-item" role="menuitem" type="button" onClick={onRetryCover}>
          {t("Retry cover")}
        </button>
      ) : null}
      {expandedPlayerOpen && track.coverSource === "musicbrainz" ? (
        <button className="menu-item" role="menuitem" type="button" aria-haspopup="dialog" onClick={onCoverInfo}>
          {t("Cover art info")}
        </button>
      ) : null}
      <button className="menu-item" role="menuitem" type="button" onClick={onEditDetails}>
        {t("Edit track details")}
      </button>
      <div className="menu-sep" />
      <button className="menu-item" role="menuitem" type="button" onClick={onRemove}>
        {t("Remove from library")}
      </button>
    </div>,
    document.querySelector("dialog:modal") ?? document.body,
    `track-menu-${track.id}`,
  );
}

export default function LibraryApp() {
  const { t, language, translateError } = useLanguage();
  const connectState = useConnectState();
  const audioElement = usePlayerStore((state) => state.audioElement);
  const tracks = usePlayerStore((state) => state.tracks);
  const playlists = usePlayerStore((state) => state.playlists);
  const queue = usePlayerStore((state) => state.queue);
  const queueIndex = usePlayerStore((state) => state.queueIndex);
  const view = usePlayerStore((state) => state.view);
  const search = usePlayerStore((state) => state.search);
  const listMode = usePlayerStore((state) => state.listMode);
  const repeat = usePlayerStore((state) => state.repeat);
  const shuffle = usePlayerStore((state) => state.shuffle);
  const isPlaying = usePlayerStore((state) => state.isPlaying);
  const playbackStatus = usePlayerStore((state) => state.playbackStatus);
  const sleepTimerEndsAt = usePlayerStore((state) => state.sleepTimerEndsAt);
  const sleepTimerEndTrackId = usePlayerStore((state) => state.sleepTimerEndTrackId);
  const setTracks = usePlayerStore((state) => state.setTracks);
  const setLibraryMeta = usePlayerStore((state) => state.setLibraryMeta);
  const setQueue = usePlayerStore((state) => state.setQueue);
  const setView = usePlayerStore((state) => state.setView);
  const setSearch = usePlayerStore((state) => state.setSearch);
  const setListMode = usePlayerStore((state) => state.setListMode);
  const setRepeat = usePlayerStore((state) => state.setRepeat);
  const setShuffle = usePlayerStore((state) => state.setShuffle);
  const setPlaying = usePlayerStore((state) => state.setPlaying);
  const setPlaybackStatus = usePlayerStore((state) => state.setPlaybackStatus);
  const setSleepTimer = usePlayerStore((state) => state.setSleepTimer);
  const lyricsByTrack = usePlayerStore((state) => state.lyricsByTrack);
  const setCachedLyrics = usePlayerStore((state) => state.setCachedLyrics);
  const toggleFavorite = usePlayerStore((state) => state.toggleFavorite);
  const setPlaylists = usePlayerStore((state) => state.setPlaylists);
  const coverInfoButtonRef = useRef<HTMLButtonElement>(null);
  const coverInfoPopoverRef = useRef<HTMLElement>(null);
  const coverInfoReturnFocusRef = useRef<HTMLElement | null>(null);
  const yearlyRecapDialogRef = useRef<HTMLDialogElement>(null);
  const mobilePlayerMenuButtonRef = useRef<HTMLButtonElement>(null);
  const sleepTimerControlRef = useRef<HTMLDivElement>(null);
  const sleepTimerPopoverRef = useRef<HTMLElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);

  const [loading, setLoading] = useState(true);
  const [offline, setOffline] = useState(() => typeof navigator !== "undefined" && !navigator.onLine);
  const loadedAccountRef = useRef<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const pullStartRef = useRef<{ x: number; y: number } | null>(null);
  const pullDistanceRef = useRef(0);
  const [pullDistance, setPullDistance] = useState(0);
  const [pullRefreshing, setPullRefreshing] = useState(false);
  const [profile, setProfile] = useState<Account | null>(null);
  const [listeningSummary, setListeningSummary] = useState<ListeningSummary | null>(null);
  const [listeningError, setListeningError] = useState<string | null>(null);
  const [yearlyRecapOpen, setYearlyRecapOpen] = useState(false);
  const [monthlyRecapSeenMonth, setMonthlyRecapSeenMonth] = useState(() => {
    if (typeof window === "undefined") return "";
    try {
      return window.localStorage.getItem("vervfy:monthly-recap-seen") ?? "";
    } catch (error) {
      console.warn("Could not read the monthly recap preference.", error);
      return "";
    }
  });
  const [toast, setToast] = useState("");
  const [queueOpen, setQueueOpen] = useState(false);
  const [lyricsOpen, setLyricsOpen] = useState(false);
  const [coverInfoTrackId, setCoverInfoTrackId] = useState<string | null>(null);
  const [visualizerOpen, setVisualizerOpen] = useState(false);
  const [sleepTimerOpen, setSleepTimerOpen] = useState(false);
  const [sleepTimerRemaining, setSleepTimerRemaining] = useState(0);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [queuePickerOpen, setQueuePickerOpen] = useState(false);
  const [queueSearch, setQueueSearch] = useState("");
  const [playlistAddTarget, setPlaylistAddTarget] = useState<string | null>(null);
  const [playlistAddSearch, setPlaylistAddSearch] = useState("");
  const [trackMenu, setTrackMenu] = useState<{
    trackId: string;
    anchor: HTMLButtonElement;
  } | null>(null);
  const [offlinePendingId, setOfflinePendingId] = useState<string | null>(null);
  const [queueDragIndex, setQueueDragIndex] = useState<number | null>(null);
  const [queueDragOverIndex, setQueueDragOverIndex] = useState<number | null>(null);
  const queuePointerDragRef = useRef<{ pointerId: number; fromIndex: number } | null>(null);
  const previewLineRef = useRef<{ trackId: string; index: number } | null>(null);
  const [playlistModal, setPlaylistModal] = useState<{
    playlist?: PlaylistRecord;
    trackId?: string;
  } | null>(null);
  const [playlistName, setPlaylistName] = useState("");
  const [playlistNameError, setPlaylistNameError] = useState(false);
  const [playlistPicker, setPlaylistPicker] = useState<string | null>(null);
  const [coverEditorTrack, setCoverEditorTrack] = useState<TrackRecord | null>(null);
  const [coverFile, setCoverFile] = useState<File | null>(null);
  const [coverPreview, setCoverPreview] = useState<string | null>(null);
  const [coverPending, setCoverPending] = useState(false);
  const [coverError, setCoverError] = useState("");
  const [applyCoverToAlbum, setApplyCoverToAlbum] = useState(false);
  const [replaceAlbumUserCovers, setReplaceAlbumUserCovers] = useState(false);
  const [metadataEditorTrack, setMetadataEditorTrack] = useState<TrackRecord | null>(null);
  const [metadataDraft, setMetadataDraft] = useState({ title: "", artist: "", album: "" });
  const [metadataPending, setMetadataPending] = useState(false);
  const [metadataError, setMetadataError] = useState("");
  const [expandedPlayerOpen, setExpandedPlayerOpen] = useState(false);
  const [playingFromView, setPlayingFromView] = useState<LibraryView | null>(null);
  const [currentTime, setCurrentTime] = useState(0);
  const [lyricsLookupFailedTrackId, setLyricsLookupFailedTrackId] = useState<string | null>(null);
  const [previewLineState, setPreviewLineState] = useState<{ trackId: string; index: number } | null>(null);
  const [duration, setDuration] = useState(0);
  const [volume, setVolume] = useState(0.7);
  const [muted, setMuted] = useState(false);
  const [uploadStatus, setUploadStatus] = useState("");
  const uploadBatchRef = useRef(false);
  const [isDraggingFiles, setIsDraggingFiles] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const playlistNameInputRef = useRef<HTMLInputElement>(null);
  const coverFileInputRef = useRef<HTMLInputElement>(null);
  const coverPreviewUrlRef = useRef<string | null>(null);
  const expandedPlayerCloseRef = useRef<HTMLButtonElement>(null);
  const expandedPlayerReturnFocusRef = useRef<HTMLElement | null>(null);
  const queuePanelRef = useRef<HTMLElement>(null);

  const baselineRef = useRef<LibraryMeta>({ favorites: [], playlists: [] });
  const etagRef = useRef<string | null>(null);
  const dirtyRef = useRef(false);
  const saveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const toastTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const offlineObjectUrlsRef = useRef(new Set<string>());
  const sessionEndedRef = useRef(false);
  const downloadAbortRef = useRef<AbortController | null>(null);
  const trackCoverPollRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const trackCoverPollAttemptsRef = useRef(0);
  const refreshTrackCoversRef = useRef<() => Promise<void>>(async () => undefined);

  useViewHistory({ contentRef, ready: !loading && !loadError });
  const removals = useUndoableRemovals();
  const pendingTrackIds = useMemo(() => new Set(removals.items.filter((item) => item.id.startsWith("track:")).map((item) => item.id.slice(6))), [removals.items]);
  const pendingPlaylistIds = useMemo(() => new Set(removals.items.filter((item) => item.id.startsWith("playlist:")).map((item) => item.id.slice(9))), [removals.items]);
  const playerSwipe = useSheetSwipe(() => setExpandedPlayerOpen(false), ".mobile-player");
  const queueSwipe = useSheetSwipe(() => setQueueOpen(false), ".side-panel");
  const shortcutsSwipe = useSheetSwipe(() => setShortcutsOpen(false), ".shortcuts-dialog");
  const queuePickerSwipe = useSheetSwipe(() => setQueuePickerOpen(false), ".queue-picker-card");
  const playlistPickerSwipe = useSheetSwipe(() => setPlaylistPicker(null), ".queue-picker-card");
  const playlistAddSwipe = useSheetSwipe(() => setPlaylistAddTarget(null), ".queue-picker-card");
  const timerSwipe = useSheetSwipe(() => setSleepTimerOpen(false), ".sleep-timer-popover, .sleep-timer-card");

  const updateProfilePhoto = useCallback((photoUrl: string | null) => {
    setProfile((current) => current ? { ...current, photo_url: photoUrl } : current);
  }, []);

  const loadListeningSummary = useCallback(async () => {
    const response = await expectOk(
      await fetchWithRetry("/api/library/listening", { cache: "no-store" }, 3),
    );
    setListeningSummary((await response.json()) as ListeningSummary);
    setListeningError(null);
  }, []);

  useEffect(() => {
    if (!profile) return;
    let cancelled = false;
    const load = async () => {
      try {
        const response = await expectOk(
          await fetchWithRetry("/api/library/listening", { cache: "no-store" }, 3),
        );
        const summary = (await response.json()) as ListeningSummary;
        if (!cancelled) {
          setListeningSummary(summary);
          setListeningError(null);
        }
      } catch (error) {
        if (!cancelled) {
          console.error("Could not load listening history.", error);
          setListeningError("Listening history could not be loaded.");
        }
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [profile]);

  const previousMonthStart = getPreviousMonthStart(listeningSummary);
  const previousMonthSummary = listeningSummary?.previousMonth ?? {
    playCount: 0,
    listenedSeconds: 0,
    topTracks: [],
    topArtists: [],
  };
  const previousMonthKey = previousMonthStart !== null
    ? new Date(previousMonthStart * 1000).toISOString().slice(0, 7)
    : "";

  const listeningMonthStart = listeningSummary?.monthStart;
  useEffect(() => {
    if (listeningMonthStart === undefined) return;
    const nextMonthStart = new Date(listeningMonthStart * 1000);
    nextMonthStart.setUTCMonth(nextMonthStart.getUTCMonth() + 1);
    const refresh = () => {
      void loadListeningSummary().catch((error: unknown) => {
        console.error("Could not refresh the monthly recap.", error);
        setListeningError("Listening history could not be loaded.");
      });
    };
    const onVisible = () => { if (!document.hidden && Date.now() >= nextMonthStart.getTime()) refresh(); };
    const interval = window.setInterval(onVisible, 60_000);
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onVisible);
    return () => { window.clearInterval(interval); document.removeEventListener("visibilitychange", onVisible); window.removeEventListener("focus", onVisible); };
  }, [listeningMonthStart, loadListeningSummary]);

  useEffect(() => {
    const shell = document.querySelector<HTMLElement>("#app > .shell");
    if (!shell) return;
    shell.inert = expandedPlayerOpen;
    return () => {
      shell.inert = false;
    };
  }, [expandedPlayerOpen]);

  useLayoutEffect(() => {
    try {
      const savedMode = window.localStorage.getItem("vervfy:list-mode");
      if (savedMode === "grid" || savedMode === "list") setListMode(savedMode);
    } catch (error) {
      console.warn("Could not read the saved list view preference.", error);
    }
  }, [setListMode]);

  useEffect(() => {
    if (expandedPlayerOpen) {
      expandedPlayerCloseRef.current?.focus();
    } else {
      expandedPlayerReturnFocusRef.current?.focus();
      expandedPlayerReturnFocusRef.current = null;
    }
  }, [expandedPlayerOpen]);

  useEffect(() => {
    if (!expandedPlayerOpen) return;
    document.body.classList.add("expanded-player-open");
    return () => document.body.classList.remove("expanded-player-open");
  }, [expandedPlayerOpen]);

  const activeTrackId = queueIndex >= 0 ? queue[queueIndex] ?? null : null;
  const currentTrack = tracks.find((track) => track.id === activeTrackId) ?? null;
  const isRemotePlayback = Boolean(
    connectState.enabled && connectState.deviceId && connectState.ownerDeviceId &&
    connectState.ownerDeviceId !== connectState.deviceId && connectState.trackId,
  );
  const remoteTrack = isRemotePlayback && connectState.trackId
    ? tracks.find((track) => track.id === connectState.trackId) ?? null
    : null;
  const playerTrack = isRemotePlayback ? remoteTrack : currentTrack;
  const remoteOwnerDevice = isRemotePlayback
    ? connectState.devices.find((device) => device.device_id === connectState.ownerDeviceId)
    : null;
  const remoteStatusKey = connectState.playing ? "Playing on another device" : "Paused on another device";
  const remotePlaybackLabel = remoteOwnerDevice
    ? t(`${connectState.playing ? "Playing" : "Paused"} on your ${remoteOwnerDevice.device_type}`)
    : t(remoteStatusKey);
  const playerIsPlaying = isRemotePlayback ? connectState.playing : isPlaying;
  const playerRepeat = isRemotePlayback ? connectState.repeat : repeat;
  const playerShuffle = isRemotePlayback ? connectState.shuffle : shuffle;
  const playerPosition = isRemotePlayback ? connectState.positionSeconds : currentTime;
  const playerDuration = playerTrack?.duration ?? duration;
  const coverInfoOpen =
    coverInfoTrackId === currentTrack?.id && currentTrack?.coverSource === "musicbrainz";
  useEffect(() => {
    if (coverInfoOpen) coverInfoPopoverRef.current?.focus();
  }, [coverInfoOpen]);
  useEffect(() => {
    if (!coverInfoOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (
        target instanceof Node &&
        !coverInfoPopoverRef.current?.contains(target) &&
        !coverInfoButtonRef.current?.contains(target)
      ) {
        setCoverInfoTrackId(null);
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [coverInfoOpen]);
  const cachedLyrics = playerTrack ? lyricsByTrack[playerTrack.id] : undefined;
  const previewLyrics = playerTrack?.customLyrics
    ? parseLyricsText(playerTrack.customLyrics, "custom")
    : cachedLyrics;
  const previewLines = previewLyrics?.lines;
  const previewLineIndex = playerTrack && previewLines
    ? previewLineState?.trackId === playerTrack.id
      ? previewLineState.index
      : activePreviewLine(previewLines, playerPosition * 1000)
    : -1;
  const previewCurrentLineIndex = previewLines?.length
    ? Math.max(0, Math.min(previewLineIndex < 0 ? 0 : previewLineIndex, previewLines.length - 1))
    : -1;
  const previewNextLineIndex = previewLineIndex < 0 ? 1 : previewCurrentLineIndex + 1;

  useEffect(() => {
    if (
      !expandedPlayerOpen ||
      !playerTrack ||
      (cachedLyrics && cachedLyrics.source !== "online-plain") ||
      playerTrack.customLyrics
    ) return;

    let cancelled = false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 6000);
    void lookupLyrics(playerTrack, controller.signal, {
      forceRefresh: cachedLyrics?.source === "online-plain",
    })
      .then((lyrics) => {
        if (
          !cancelled &&
          lyrics.source !== "none" &&
          !(lyrics.source === "online-plain" && cachedLyrics?.source === "online-plain")
        ) {
          setCachedLyrics(playerTrack.id, lyrics);
        }
      })
      .catch(() => {
        if (!cancelled) setLyricsLookupFailedTrackId(playerTrack.id);
      })
      .finally(() => clearTimeout(timeout));

    return () => {
      cancelled = true;
      controller.abort();
      clearTimeout(timeout);
    };
  }, [cachedLyrics, playerTrack, expandedPlayerOpen, setCachedLyrics]);

  useEffect(() => {
    if (!expandedPlayerOpen || !playerTrack || !previewLines?.length) return;

    let frame = 0;
    const update = () => {
      const time = isRemotePlayback ? connectState.positionSeconds : audioElement?.currentTime ?? currentTime;
      const next = { trackId: playerTrack.id, index: activePreviewLine(previewLines, time * 1000) };
      const previous = previewLineRef.current;
      if (previous?.trackId !== next.trackId || previous.index !== next.index) {
        previewLineRef.current = next;
        setPreviewLineState(next);
      }
      frame = requestAnimationFrame(update);
    };
    frame = requestAnimationFrame(update);
    return () => cancelAnimationFrame(frame);
  }, [audioElement, connectState.positionSeconds, currentTime, expandedPlayerOpen, isRemotePlayback, playerTrack, previewLines]);

  const tracksById = useMemo(
    () => new Map(tracks.map((track) => [track.id, track])),
    [tracks],
  );
  const rediscoveryTracks = useMemo(() => {
    if (!listeningSummary) return [];
    const cutoff = listeningSummary.asOf - 30 * 24 * 60 * 60;
    return tracks
      .filter((track) => {
        const lastPlayedAt = listeningSummary.lastPlayedAt[track.id];
        return lastPlayedAt !== undefined && lastPlayedAt < cutoff;
      })
      .sort((first, second) => {
        const firstPlayedAt = listeningSummary.lastPlayedAt[first.id] ?? 0;
        const secondPlayedAt = listeningSummary.lastPlayedAt[second.id] ?? 0;
        return firstPlayedAt - secondPlayedAt;
      });
  }, [listeningSummary, tracks]);
  const hasRediscoveryPlaylist = playlists.some((playlist) => playlist.name === "Rediscover");
  const recapMonthLabel = listeningSummary
    ? new Intl.DateTimeFormat(language, {
        month: "long",
        year: "numeric",
        timeZone: "UTC",
      }).format(
        new Date(listeningSummary.monthStart * 1000),
      )
    : "";
  const recapPreviousMonthLabel = listeningSummary && previousMonthStart !== null
    ? new Intl.DateTimeFormat(language, {
        month: "long",
        year: "numeric",
        timeZone: "UTC",
      }).format(new Date(previousMonthStart * 1000))
    : "";
  const recapTrackDateFormatter = useMemo(
    () => new Intl.DateTimeFormat(language, { month: "short", day: "numeric", year: "numeric" }),
    [language],
  );
  const recapNumberFormatter = useMemo(
    () => new Intl.NumberFormat(language),
    [language],
  );
  const canOpenYearlyRecap = listeningSummary
    ? new Date(listeningSummary.asOf * 1000).getUTCMonth() === 11
    : false;
  const acknowledgeMonthlyRecap = () => {
    if (!previousMonthKey) return;
    try {
      window.localStorage.setItem("vervfy:monthly-recap-seen", previousMonthKey);
    } catch (error) {
      console.warn("Could not save the monthly recap preference.", error);
    }
    setMonthlyRecapSeenMonth(previousMonthKey);
  };
  useEffect(() => {
    if (yearlyRecapOpen && yearlyRecapDialogRef.current && !yearlyRecapDialogRef.current.open) {
      yearlyRecapDialogRef.current.showModal();
    }
  }, [yearlyRecapOpen]);
  const trackMenuTrack = trackMenu ? tracksById.get(trackMenu.trackId) ?? null : null;
  const title = t(viewName(view, playlists));
  const playlistForView = view.startsWith("playlist:")
    ? playlists.find((playlist) => `playlist:${playlist.id}` === view)
    : null;

  const visibleTracks = useMemo(() => {
    let list = tracks.filter((track) => !pendingTrackIds.has(track.id));
    if (view === "offline") list = list.filter((track) => track.offline);
    if (view === "favorites") list = list.filter((track) => track.favorite);
    if (view.startsWith("playlist:")) {
      const playlist = playlists.find((item) => `playlist:${item.id}` === view);
      const ids = new Set(playlist?.trackIds ?? []);
      list = list.filter((track) => ids.has(track.id));
    }
    const query = search.trim().toLocaleLowerCase();
    if (query) {
      list = list.filter((track) =>
        `${track.title} ${track.artist} ${track.album}`.toLocaleLowerCase().includes(query),
      );
    }
    if (view.startsWith("artist:")) {
      const artistName = decodeURIComponent(view.slice("artist:".length)).toLocaleLowerCase();
      list = list.filter((track) => track.artist.toLocaleLowerCase().includes(artistName));
    }
    return list;
  }, [pendingTrackIds, playlists, search, tracks, view]);
  const filteredPlaylists = useMemo(() => {
    const query = search.trim().toLocaleLowerCase();
    const available = playlists.filter((playlist) => !pendingPlaylistIds.has(playlist.id));
    return query
      ? available.filter((playlist) =>
          playlist.name.toLocaleLowerCase().includes(query),
        )
      : available;
  }, [pendingPlaylistIds, playlists, search]);
  const playlistRecommendations = useMemo(() => {
    const cutoff = (listeningSummary?.asOf ?? 0) - 30 * 24 * 60 * 60;
    return playlists
      .map((playlist) => ({
        playlist,
        tracks: playlist.trackIds
          .map((trackId) => tracksById.get(trackId))
          .filter((track): track is TrackRecord => Boolean(track)),
      }))
      .filter(({ playlist, tracks }) =>
        tracks.length > 0 &&
        (playlist.lastPlayedAt == null || playlist.lastPlayedAt < cutoff),
      )
      .sort((first, second) =>
        (first.playlist.lastPlayedAt ?? 0) - (second.playlist.lastPlayedAt ?? 0),
      )
      .slice(0, 3);
  }, [listeningSummary?.asOf, playlists, tracksById]);

  const notify = useCallback((message: string) => {
    setToast(message);
    if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
    toastTimeoutRef.current = setTimeout(() => setToast(""), 2600);
  }, []);

  const refreshListeningAfterPlayback = useCallback(() => {
    void loadListeningSummary().catch((error: unknown) => {
      console.error("Could not load listening history.", error);
      setListeningError("Listening history could not be loaded. Recaps may be out of date.");
    });
  }, [loadListeningSummary]);

  useEffect(() => {
    const controller = getPlaybackController();
    if (!controller) return;
    controller.setUiCallbacks({
      notify,
      listeningUpdated: refreshListeningAfterPlayback,
    });
    return () => controller.setUiCallbacks(null);
  }, [audioElement, notify, refreshListeningAfterPlayback]);

  const reloadTracks = useCallback(async () => {
    trackCoverPollAttemptsRef.current = 0;
    if (trackCoverPollRef.current) clearTimeout(trackCoverPollRef.current);
    const response = await expectOk(
      await fetchWithRetry("/api/tracks", { cache: "no-store" }, 3),
    );
    const payload = (await response.json()) as { tracks: ServerTrack[] };
    const previousTracks = usePlayerStore.getState().tracks;
    const previousById = new Map(previousTracks.map((track) => [track.id, track]));
    const nextTracks = payload.tracks.map((track): TrackRecord => {
      const previous = previousById.get(track.id);
      const keepCachedImage =
        previous?.coverSource === "audiodb" &&
        !track.has_cover &&
        (track.cover_source === "placeholder" || track.cover_source === "generated");
      const fallback = coverUrlForTrack(track);
      return {
        id: track.id,
        title: track.title || "Unknown title",
        artist: track.artist || "Unknown artist",
        album: track.album || "Unknown album",
        duration: track.duration || 0,
        hasCover: track.has_cover,
        coverUrl: keepCachedImage ? previous.coverUrl : fallback,
        remoteCoverUrl: keepCachedImage ? previous.remoteCoverUrl : fallback,
        streamUrl: track.stream_url,
        leaseUrl: track.lease_url,
        coverSource: keepCachedImage ? "audiodb" : track.cover_source ?? "unknown",
        offlineUrl: previous?.offlineUrl ?? null,
        offline: previous?.offline ?? false,
        favorite: previous?.favorite ?? false,
        customLyrics: track.custom_lyrics ?? previous?.customLyrics ?? null,
      };
    });
    setTracks(nextTracks);
    void refreshTrackCoversRef.current();
  }, [setTracks]);

  const refreshTrackCovers = useCallback(async () => {
    if (trackCoverPollAttemptsRef.current >= 20) return;
    trackCoverPollAttemptsRef.current += 1;
    try {
      const response = await expectOk(
        await fetchWithRetry("/api/tracks/covers", { cache: "no-store" }, 2),
      );
      const payload = (await response.json()) as {
        covers: Record<
          string,
          {
            cover_url: string | null;
            cover_source?: TrackRecord["coverSource"];
            status: string;
          }
        >;
        pending: boolean;
      };
      const cached = payload.covers ?? {};
      setTracks(
        usePlayerStore.getState().tracks.map((track) => {
          const result = cached[track.id];
          if (
            !result?.cover_url ||
            track.offline ||
            track.hasCover ||
            track.coverSource === "embedded" ||
            track.coverSource === "upload" ||
            track.coverSource === "user" ||
            track.coverSource === "musicbrainz" ||
            track.coverSource === "audiodb"
          ) {
            return track;
          }
          const coverUrl = coverUrlForTrack({
            ...track,
            has_cover: track.hasCover ?? false,
            cover_url: result.cover_url,
            cover_source: result.cover_source ?? "generated",
          });
          return {
            ...track,
            coverUrl,
            remoteCoverUrl: coverUrl,
            coverSource: result.cover_source ?? "generated",
          };
        }),
      );
      if (trackCoverPollRef.current) clearTimeout(trackCoverPollRef.current);
      if (payload.pending && trackCoverPollAttemptsRef.current < 20) {
        trackCoverPollRef.current = setTimeout(
          () => void refreshTrackCoversRef.current(),
          Math.min(trackCoverPollAttemptsRef.current * 750, 3_000),
        );
      }
    } catch (error) {
      console.warn("[covers] Could not refresh track covers.", error);
      if (trackCoverPollRef.current) clearTimeout(trackCoverPollRef.current);
      if (trackCoverPollAttemptsRef.current < 20) {
        trackCoverPollRef.current = setTimeout(
          () => void refreshTrackCoversRef.current(),
          Math.min(trackCoverPollAttemptsRef.current * 750, 3_000),
        );
      }
    }
  }, [setTracks]);
  useEffect(() => {
    refreshTrackCoversRef.current = refreshTrackCovers;
  }, [refreshTrackCovers]);

  useEffect(
    () => () => {
      if (trackCoverPollRef.current) clearTimeout(trackCoverPollRef.current);
    },
    [],
  );

  function openCoverEditor(track: TrackRecord) {
    setTrackMenu(null);
    setExpandedPlayerOpen(false);
    setCoverFile(null);
    setCoverError("");
    setApplyCoverToAlbum(false);
    setReplaceAlbumUserCovers(false);
    setCoverEditorTrack(track);
  }

  function closeCoverEditor() {
    if (coverPreviewUrlRef.current) URL.revokeObjectURL(coverPreviewUrlRef.current);
    coverPreviewUrlRef.current = null;
    setCoverPreview(null);
    setCoverFile(null);
    setCoverError("");
    setApplyCoverToAlbum(false);
    setReplaceAlbumUserCovers(false);
    setCoverEditorTrack(null);
  }

  function openMetadataEditor(track: TrackRecord) {
    setTrackMenu(null);
    setExpandedPlayerOpen(false);
    setMetadataDraft({ title: track.title, artist: track.artist, album: track.album });
    setMetadataError("");
    setMetadataEditorTrack(track);
  }

  async function saveCover() {
    if (!coverEditorTrack || !coverFile) {
      setCoverError(t("Choose cover image."));
      return;
    }
    setCoverPending(true);
    setCoverError("");
    try {
      const form = new FormData();
      form.append("file", coverFile);
      form.append("apply_to_album", String(applyCoverToAlbum));
      form.append("replace_user_covers", String(applyCoverToAlbum && replaceAlbumUserCovers));
      await expectOk(
        await apiFetch(
          `/api/tracks/${encodeURIComponent(coverEditorTrack.id)}/cover`,
          { method: "PUT", body: form },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      if (profile?.id) {
        await invalidatePrivateArtworkForTrack(profile.id, coverEditorTrack.id);
      }
      await reloadTracks();
      notify(t("Cover updated."));
      closeCoverEditor();
    } catch (error) {
      setCoverError(translateError(error instanceof Error ? error.message : "", "Could not update cover."));
    } finally {
      setCoverPending(false);
    }
  }

  async function removeCover() {
    if (!coverEditorTrack) return;
    setCoverPending(true);
    setCoverError("");
    try {
      await expectOk(
        await apiFetch(
          `/api/tracks/${encodeURIComponent(coverEditorTrack.id)}/cover`,
          { method: "DELETE" },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      if (profile?.id) {
        await invalidatePrivateArtworkForTrack(profile.id, coverEditorTrack.id);
      }
      await reloadTracks();
      notify(t("Cover removed."));
      closeCoverEditor();
    } catch (error) {
      setCoverError(translateError(error instanceof Error ? error.message : "", "Could not remove cover."));
    } finally {
      setCoverPending(false);
    }
  }

  async function recoverEmbeddedCover() {
    if (!coverEditorTrack) return;
    setCoverPending(true);
    setCoverError("");
    try {
      await expectOk(
        await apiFetch(
          `/api/tracks/${encodeURIComponent(coverEditorTrack.id)}/cover/recover`,
          { method: "POST" },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      if (profile?.id) {
        await invalidatePrivateArtworkForTrack(profile.id, coverEditorTrack.id);
      }
      await reloadTracks();
      notify(t("Embedded cover recovered."));
    } catch (error) {
      setCoverError(translateError(error instanceof Error ? error.message : "", "Could not recover the embedded cover."));
    } finally {
      setCoverPending(false);
    }
  }

  async function saveTrackDetails(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!metadataEditorTrack) return;
    setMetadataPending(true);
    setMetadataError("");
    try {
      await expectOk(
        await apiFetch(
          `/api/tracks/${encodeURIComponent(metadataEditorTrack.id)}`,
          {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              title: metadataDraft.title.trim(),
              artist: metadataDraft.artist.trim(),
              album: metadataDraft.album.trim(),
            }),
          },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      await reloadTracks();
      setMetadataEditorTrack(null);
      notify(t("Track details saved."));
    } catch (error) {
      setMetadataError(
        translateError(error instanceof Error ? error.message : "", "Could not update track details."),
      );
    } finally {
      setMetadataPending(false);
    }
  }

  const uploadFiles = useCallback(
    async (selectedFiles: FileList | File[]) => {
      if (uploadBatchRef.current) return;
      uploadBatchRef.current = true;
      try {
      const files = Array.from(selectedFiles).filter(
        (file) =>
          file.type.startsWith("audio/") ||
          ((!file.type || file.type === "application/octet-stream") &&
            AUDIO_FILE_EXTENSION.test(file.name)),
      );
      if (files.length === 0) {
        notify(t("No audio files found in that selection."));
        return;
      }

      let added = 0;
      let failed = 0;
      let firstFailure = "";
      let rateLimited = false;
      let nextFileIndex = 0;
      let completedFiles = 0;
      const knownTrackIds = new Set(
        usePlayerStore.getState().tracks.map((track) => track.id),
      );
      setUploadStatus(t("Uploading {completed}/{total}…").replace("{completed}", "0").replace("{total}", String(files.length)));
      const uploadNext = async () => {
        while (!rateLimited) {
          const index = nextFileIndex;
          nextFileIndex += 1;
          if (index >= files.length) return;
          const file = files[index];
          try {
            const response = await uploadWithRetry("/api/library/upload", file);
            const uploadResult = (await response.json()) as
              | ServerTrack
              | { id: string; status: "processing" };
            let uploadedTrack: ServerTrack | undefined;
            let resolvedFromReload = false;

            if ("status" in uploadResult && uploadResult.status === "processing") {
              for (let attempt = 0; attempt < 60; attempt += 1) {
                await new Promise((resolve) => setTimeout(resolve, 1000));
                const statusResponse = await expectOk(
                  await apiFetch(
                    `/api/library/upload/${encodeURIComponent(uploadResult.id)}`,
                  ),
                );
                const status = (await statusResponse.json()) as {
                  status: string;
                  error?: string | null;
                  track?: ServerTrack;
                  track_id?: string;
                };
                if (status.status === "completed") {
                  uploadedTrack = status.track;
                  if (!uploadedTrack) {
                    await reloadTracks();
                    const refreshedTrack = usePlayerStore.getState().tracks.find(
                      (track) => track.id === status.track_id,
                    );
                    if (!refreshedTrack) {
                      throw new Error("Upload completed but the track is not available yet.");
                    }
                    resolvedFromReload = true;
                  }
                  break;
                }
                if (status.status === "failed") {
                  throw new Error(status.error || "Upload processing failed.");
                }
              }
              if (!uploadedTrack && !resolvedFromReload) {
                throw new Error("Upload is still processing; refresh the library shortly.");
              }
            } else if ("title" in uploadResult && "stream_url" in uploadResult) {
              uploadedTrack = uploadResult;
            } else {
              throw new Error("The upload response was not recognized.");
            }

            if (uploadedTrack) {
              if (!knownTrackIds.has(uploadedTrack.id)) {
                knownTrackIds.add(uploadedTrack.id);
                added += 1;
              }
              // Publish each completed upload immediately, even when the user
              // selected a batch of files that are still uploading in parallel.
              await reloadTracks();
            } else if (resolvedFromReload) {
              added += 1;
            }
          } catch (error) {
            failed += 1;
            firstFailure =
              firstFailure ||
              translateError(error instanceof Error ? error.message : "", "Upload failed.");
            if (
              error &&
              typeof error === "object" &&
              "status" in error &&
              error.status === 429
            ) {
              rateLimited = true;
              return;
            }
          } finally {
            completedFiles += 1;
            if (completedFiles % 4 === 0 || completedFiles === files.length) {
              setUploadStatus(t("Uploading {completed}/{total}…").replace("{completed}", String(completedFiles)).replace("{total}", String(files.length)));
            }
          }
        }
      };
      await Promise.all(
        Array.from({ length: Math.min(3, files.length) }, () => uploadNext()),
      );

      setUploadStatus("");
      if (rateLimited) {
        notify(t("{count} tracks uploaded; the rest were rate limited. Try again later.").replace("{count}", String(added)));
      } else if (added > 0 && failed > 0) {
        notify(t("Saved {added} tracks; {failed} failed: {error}").replace("{added}", String(added)).replace("{failed}", String(failed)).replace("{error}", firstFailure));
      } else if (added > 0) {
        notify(t(added === 1 ? "Saved {count} track to your library." : "Saved {count} tracks to your library.").replace("{count}", String(added)));
      } else if (failed > 0) {
        notify(files.length === 1
          ? t("Upload failed: {error}").replace("{error}", firstFailure)
          : t("{count} uploads failed: {error}").replace("{count}", String(failed)).replace("{error}", firstFailure));
      } else {
        notify(t("Those tracks were already in your library."));
      }
      } finally {
        uploadBatchRef.current = false;
      }
    },
    [notify, reloadTracks, t, translateError],
  );

  async function retryCoverLookup(track: TrackRecord) {
    setTrackMenu(null);
    try {
      await expectOk(
        await apiFetch(
          `/api/tracks/${encodeURIComponent(track.id)}/cover/retry`,
          { method: "POST" },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      notify(t("Cover lookup queued."));
      window.setTimeout(() => {
        void reloadTracks();
      }, 2500);
    } catch (error) {
      notify(translateError(error instanceof Error ? error.message : "", "Could not retry cover lookup."));
    }
  }

  const applyMeta = useCallback(
    (meta: LibraryMeta) => {
      const trackIds = new Set(usePlayerStore.getState().tracks.map((track) => track.id));
      const filtered = {
        favorites: meta.favorites.filter((id) => trackIds.has(id)),
        playlists: meta.playlists.map((playlist) => ({
          ...playlist,
          trackIds: playlist.trackIds.filter((id) => trackIds.has(id)),
        })),
      };
      setLibraryMeta(filtered.favorites, filtered.playlists);
    },
    [setLibraryMeta],
  );

  const saveMeta = useCallback(() => {
    dirtyRef.current = true;
    const save = async () => {
      let snapshot = getMetaFromStore();
      const accountId = loadedAccountRef.current;
      if (accountId) {
        try { await writeOfflineValue(accountId, "library-meta", snapshot); }
        catch (error) { console.warn("Could not persist the offline library metadata.", error); }
      }
      if (!etagRef.current) return;
      let conflictRetries = 0;
      while (true) {
        const etag = etagRef.current;
        if (!etag) return;
        const serialized = JSON.stringify(snapshot);
        const response = await apiFetch(
          "/api/library/state",
          {
            method: "PUT",
            keepalive: new TextEncoder().encode(serialized).byteLength < 60_000,
            headers: {
              "Content-Type": "application/json",
              "If-Match": etag,
            },
            body: serialized,
          },
          { csrf: true, retryCsrfOnForbidden: true },
        );

        if (response.status === 409 && conflictRetries < 2) {
          const latestResponse = await expectOk(
            await fetchWithRetry("/api/library/state", { cache: "no-store" }, 3),
          );
          const remote = normalizeMeta((await latestResponse.json()) as LibraryState);
          const latestLocal = getMetaFromStore();
          const merged = mergeUnsavedMeta(remote, baselineRef.current, latestLocal);
          etagRef.current = latestResponse.headers.get("ETag");
          baselineRef.current = remote;
          applyMeta(merged);
          snapshot = merged;
          conflictRetries += 1;
          continue;
        }
        await expectOk(response);
        etagRef.current = response.headers.get("ETag") ?? etagRef.current;
        baselineRef.current = normalizeMeta((await response.json()) as LibraryState);
        if (librarySnapshot?.account.id === loadedAccountRef.current) {
          librarySnapshot = { ...librarySnapshot, meta: baselineRef.current, etag: etagRef.current };
        }
        dirtyRef.current = !sameMeta(getMetaFromStore(), snapshot);
        return;
      }
    };

    const queuedSave = saveQueueRef.current.then(save, save);
    saveQueueRef.current = queuedSave.catch((error: unknown) => {
      dirtyRef.current = true;
      notify(
        error instanceof Error
          ? t("Library changes could not be synced: {error}").replace(
              "{error}",
              translateError(error.message, "Could not load your library."),
            )
          : t("Library changes could not be synced: {error}").replace(
              "{error}",
              t("Could not load your library."),
            ),
      );
    });
    return saveQueueRef.current;
  }, [applyMeta, notify, t, translateError]);

  const createRediscoveryPlaylist = useCallback(() => {
    if (rediscoveryTracks.length === 0) return;
    const state = usePlayerStore.getState();
    const existing = state.playlists.find((playlist) => playlist.name === "Rediscover");
    const playlist: PlaylistRecord = existing
      ? { ...existing, trackIds: rediscoveryTracks.map((track) => track.id) }
      : {
          id: crypto.randomUUID().replaceAll("-", ""),
          name: "Rediscover",
          trackIds: rediscoveryTracks.map((track) => track.id),
        };
    setPlaylists(
      existing
        ? state.playlists.map((item) => (item.id === existing.id ? playlist : item))
        : [...state.playlists, playlist],
    );
    void saveMeta();
    notify(t(existing ? "Updated your Rediscover playlist." : "Created your Rediscover playlist."));
  }, [notify, rediscoveryTracks, saveMeta, setPlaylists, t]);

  const startTrack = useCallback(
    (trackId: string, debounceSkip = false, automaticTransition = false) => {
      getPlaybackController()?.startTrack(trackId, debounceSkip, automaticTransition);
    },
    [],
  );
  const playQueueIndex = useCallback(
    (index: number, debounceSkip = false, automaticTransition = false) => {
      getPlaybackController()?.playQueueIndex(index, debounceSkip, automaticTransition);
    },
    [],
  );
  const playNext = useCallback((automatic: boolean) => {
    getPlaybackController()?.playNext(automatic);
  }, []);
  const playFromList = useCallback(
    (list: TrackRecord[], trackId: string, playlistId?: string) => {
      const ids = list.map((track) => track.id);
      const index = ids.indexOf(trackId);
      if (index < 0) return;
      const sourcePlaylistId =
        playlistId ?? (view.startsWith("playlist:") ? view.slice("playlist:".length) : null);
      getPlaybackController()?.setPlaylistContext(sourcePlaylistId);
      setPlayingFromView(sourcePlaylistId ? `playlist:${sourcePlaylistId}` : view);
      getPlaybackController()?.setInitialShuffleHistory(index);
      setQueue(ids, index);
      startTrack(trackId);
    },
    [setQueue, startTrack, view],
  );

  useEffect(() => {
    const panel = queuePanelRef.current;
    if (!panel) return;
    panel.inert = !queueOpen;
    if (queueOpen) panel.removeAttribute("aria-hidden");
    else panel.setAttribute("aria-hidden", "true");
  }, [queueOpen]);

  useEffect(() => {
    if (!sleepTimerEndsAt) return;
    const updateRemaining = () => {
      const remaining = Math.ceil((sleepTimerEndsAt - Date.now()) / 1000);
      setSleepTimerRemaining(Math.max(0, remaining));
    };
    updateRemaining();
    const interval = window.setInterval(updateRemaining, 1000);
    return () => window.clearInterval(interval);
  }, [sleepTimerEndsAt]);

  useEffect(() => {
    if (!sleepTimerOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (
        event.target instanceof Node &&
        !sleepTimerControlRef.current?.contains(event.target) &&
        !sleepTimerPopoverRef.current?.contains(event.target)
      ) {
        setSleepTimerOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setSleepTimerOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [sleepTimerOpen]);

  useEffect(() => {
    if (!trackMenu) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!(event.target instanceof Element)) return;
      if (
        event.target.closest(".track-context-menu") ||
        event.target.closest("[data-track-menu-trigger]")
      ) {
        return;
      }
      setTrackMenu(null);
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [trackMenu]);


  const playPrevious = useCallback(() => {
    getPlaybackController()?.playPrevious();
  }, []);

  const togglePlayback = useCallback(() => {
    if (!audioElement) return;
    if (!currentTrack) {
      if (visibleTracks[0]) playFromList(visibleTracks, visibleTracks[0].id);
      return;
    }
    getPlaybackController()?.togglePlayback(currentTrack.id);
  }, [
    audioElement,
    currentTrack,
    playFromList,
    visibleTracks,
  ]);

  const toggleCurrentFavorite = useCallback(() => {
    const state = usePlayerStore.getState();
    const trackId = state.queue[state.queueIndex];
    if (!trackId) return;
    state.toggleFavorite(trackId);
    void saveMeta();
  }, [saveMeta]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target;
      if (
        target instanceof HTMLElement &&
        (target.isContentEditable ||
          ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName))
      ) {
        if (event.key === "Escape") target.blur();
        return;
      }
      if (event.key !== "Escape" && target instanceof Element) {
        // Clicking navigation or playback leaves a button focused. Keep global
        // shortcuts available there while preserving native control activation.
        if (target.closest('[role="slider"], [role="menu"], [role="dialog"], dialog, [contenteditable]:not([contenteditable="false"])')) return;
        if (
          (event.key === " " || event.key === "Enter") &&
          target.closest('button, a, summary, [role="button"]')
        ) return;
      }
      if (
        event.key === "/" &&
        !event.shiftKey &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey
      ) {
        event.preventDefault();
        document.querySelector<HTMLInputElement>(".search-wrap input")?.focus();
        return;
      }
      if (event.key === "Escape") {
        setExpandedPlayerOpen(false);
        setLyricsOpen(false);
        setCoverInfoTrackId(null);
        if (coverInfoOpen) coverInfoButtonRef.current?.focus();
        setVisualizerOpen(false);
        setQueueOpen(false);
        setPlaylistPicker(null);
        setPlaylistModal(null);
        setShortcutsOpen(false);
        setTrackMenu(null);
        return;
      }
      if (event.key === "?" || (event.key === "/" && event.shiftKey)) {
        setShortcutsOpen((current) => !current);
        return;
      }
      switch (event.key) {
        case " ":
          event.preventDefault();
          togglePlayback();
          break;
        case "ArrowRight":
          event.preventDefault();
          if (event.shiftKey) playNext(false);
          else seekAudio(usePlayerStore.getState().audioElement, 5);
          break;
        case "ArrowLeft":
          event.preventDefault();
          if (event.shiftKey) playPrevious();
          else seekAudio(usePlayerStore.getState().audioElement, -5);
          break;
        case "ArrowUp":
          event.preventDefault();
          setVolume((current) => Math.min(1, current + 0.05));
          break;
        case "ArrowDown":
          event.preventDefault();
          setVolume((current) => Math.max(0, current - 0.05));
          break;
        case "m":
        case "M":
          setMuted((current) => !current);
          break;
        case "f":
        case "F":
          toggleCurrentFavorite();
          break;
        case "l":
        case "L":
          if (!window.matchMedia("(max-width: 900px)").matches) {
            setLyricsOpen((current) => !current);
          }
          break;
        case "v":
        case "V":
          setVisualizerOpen((current) => !current);
          break;
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [coverInfoOpen, playNext, playPrevious, toggleCurrentFavorite, togglePlayback]);

  useEffect(() => {
    let cancelled = false;
    const onSessionEnd = () => {
      cancelled = true;
      sessionEndedRef.current = true;
      downloadAbortRef.current?.abort();
      librarySnapshot = null;
      offlineObjectUrlsRef.current.forEach((url) => URL.revokeObjectURL(url));
      offlineObjectUrlsRef.current.clear();
    };
    window.addEventListener(SESSION_ENDED, onSessionEnd);
    let inFlight = false;
    let lastRefresh = 0;
    async function loadLibrary() {
      if (inFlight || cancelled) return;
      if (dirtyRef.current && etagRef.current) {
        await saveMeta();
        if (dirtyRef.current || cancelled) return;
      }
      const baselineAtStart = baselineRef.current;
      const accountAtStart = loadedAccountRef.current;
      const tracksAtStart = new Map(usePlayerStore.getState().tracks.map((track) => [track.id, track]));
      inFlight = true;
      lastRefresh = Date.now();
      setLoading(loadedAccountRef.current === null);
      setLoadError(null);
      try {
        if (!navigator.onLine) throw new Error("Device is offline; restore the saved library locally.");
        const accountRequest = fetchWithRetry("/api/me", { cache: "no-store" }, 3)
          .then(expectOk).then((response) => response.json() as Promise<Account>)
          .then((account) => {
            if (cancelled) return account;
            if (loadedAccountRef.current && loadedAccountRef.current !== account.id) {
              setLoading(true);
              setTracks([]);
              setLibraryMeta([], []);
              setProfile(account);
              getPlaybackController()?.stop();
              setQueue([], -1);
              baselineRef.current = { favorites: [], playlists: [] };
              etagRef.current = null;
              loadedAccountRef.current = null;
            }
            const cached = librarySnapshot;
            if (!loadedAccountRef.current && cached?.account.id === account.id && Date.now() - cached.savedAt < 5 * 60_000) {
              setProfile(account);
              setTracks(recordsFromServer(cached.tracks));
              baselineRef.current = cached.meta;
              etagRef.current = cached.etag;
              applyMeta(cached.meta);
              loadedAccountRef.current = account.id;
              setLoading(false);
            }
            return account;
          });
        const [tracksResponse, stateResponse, account] = await Promise.all([
          fetchWithRetry("/api/tracks", { cache: "no-store" }, 3),
          fetchWithRetry("/api/library/state", { cache: "no-store" }, 3),
          accountRequest,
        ]);
        await expectOk(tracksResponse);
        await expectOk(stateResponse);
        const payload = (await tracksResponse.json()) as { tracks: ServerTrack[] };
        const previousTracksById = new Map(
          usePlayerStore.getState().tracks.map((track) => [track.id, track]),
        );
        const nextTracks = recordsFromServer(payload.tracks);
        const remoteMeta = normalizeMeta((await stateResponse.json()) as LibraryState);
        const legacyMeta = await readLegacyMeta();
        let offlineRecords: OfflineTrackRecord[] = [];
        try {
          offlineRecords = await readOfflineTracks(account.id);
        } catch (error) {
          console.error("Could not load saved offline tracks.", error);
          notify(t("Saved offline tracks could not be loaded from this browser."));
        }
        if (cancelled) return;
        const offlineById = new Map(offlineRecords.map((record) => [record.trackId, record]));
        for (const track of nextTracks) {
          const record = offlineById.get(track.id);
          if (!record) continue;
          const previous = previousTracksById.get(track.id);
          const offlineUrl = previous?.offlineUrl ?? URL.createObjectURL(record.audio);
          if (!previous?.offlineUrl) offlineObjectUrlsRef.current.add(offlineUrl);
          track.offlineUrl = offlineUrl;
          track.offline = true;
          track.customLyrics = record.customLyrics ?? track.customLyrics;
          if (record.cover instanceof Blob) {
            const previousCoverUrl = previous?.coverUrl.startsWith("blob:")
              ? previous.coverUrl
              : null;
            const coverUrl = previousCoverUrl ?? URL.createObjectURL(record.cover);
            if (!previousCoverUrl) offlineObjectUrlsRef.current.add(coverUrl);
            track.coverUrl = coverUrl;
          }
        }
        const loadedTrackIds = new Set(nextTracks.map((track) => track.id));
        for (const record of offlineRecords) {
          if (loadedTrackIds.has(record.trackId)) continue;
          const previous = previousTracksById.get(record.trackId);
          const offlineUrl = previous?.offlineUrl ?? URL.createObjectURL(record.audio);
          if (!previous?.offlineUrl) offlineObjectUrlsRef.current.add(offlineUrl);
          const fallbackCover = generateAura(`${record.artist}|${record.album}|${record.title}`);
          let coverUrl = fallbackCover;
          if (record.cover instanceof Blob) {
            const previousCoverUrl = previous?.coverUrl.startsWith("blob:")
              ? previous.coverUrl
              : null;
            coverUrl = previousCoverUrl ?? URL.createObjectURL(record.cover);
            if (!previousCoverUrl) offlineObjectUrlsRef.current.add(coverUrl);
          }
          nextTracks.push({
            id: record.trackId,
            title: record.title || "Unknown title",
            artist: record.artist || "Unknown artist",
            album: record.album || "Unknown album",
            duration: record.duration || 0,
            coverUrl,
            remoteCoverUrl: fallbackCover,
            streamUrl: "",
            offlineUrl,
            offline: true,
            favorite: false,
            customLyrics: record.customLyrics,
          });
        }
        const latestMeta = dirtyRef.current || baselineRef.current !== baselineAtStart ? getMetaFromStore() : null;
        try {
          let cacheKey = localStorage.getItem(B2_CACHE_SESSION);
          if (!cacheKey) {
            cacheKey = crypto.randomUUID() + "." + btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32))));
            localStorage.setItem(B2_CACHE_SESSION, cacheKey);
          }
          localStorage.setItem(OFFLINE_ACCOUNT, account.id);
        } catch { /* Offline mode stays unavailable if browser storage is blocked. */ }
        if (accountAtStart === account.id) {
          const liveById = new Map(usePlayerStore.getState().tracks.map((track) => [track.id, track]));
          // A refresh started before an edit must not undo that edit or resurrect a removed track.
          for (let index = nextTracks.length - 1; index >= 0; index--) {
            const track = nextTracks[index];
            const before = tracksAtStart.get(track.id);
            const live = liveById.get(track.id);
            if (before && !live) { nextTracks.splice(index, 1); continue; }
            if (!before || !live) continue;
            const preserve = <K extends keyof TrackRecord>(field: K) => {
              if (live[field] !== before[field]) track[field] = live[field];
            };
            for (const field of ["title", "artist", "album", "customLyrics", "coverUrl", "remoteCoverUrl", "coverSource", "hasCover", "offline", "offlineUrl"] as const) preserve(field);
          }
          const nextIds = new Set(nextTracks.map((track) => track.id));
          for (const live of liveById.values()) {
            if (!tracksAtStart.has(live.id) && !nextIds.has(live.id)) nextTracks.push(live);
          }
        }
        setProfile(account);
        setTracks(nextTracks);
        loadedAccountRef.current = account.id;
        librarySnapshot = { account, tracks: payload.tracks, meta: remoteMeta, etag: stateResponse.headers.get("ETag"), savedAt: Date.now() };
        trackCoverPollAttemptsRef.current = 0;
        if (trackCoverPollRef.current) clearTimeout(trackCoverPollRef.current);
        void refreshTrackCoversRef.current();
        if (!latestMeta) {
          baselineRef.current = remoteMeta;
          etagRef.current = stateResponse.headers.get("ETag");
        }
        if (latestMeta) {
          applyMeta(latestMeta);
          baselineRef.current = remoteMeta;
          etagRef.current = stateResponse.headers.get("ETag");
          dirtyRef.current = !sameMeta(remoteMeta, latestMeta);
          void writeOfflineValue(account.id, "library-meta", latestMeta).catch((error: unknown) =>
            console.warn("Could not persist the offline library metadata.", error));
          if (dirtyRef.current) void saveMeta();
        } else if (
          remoteMeta.favorites.length === 0 &&
          remoteMeta.playlists.length === 0 &&
          legacyMeta &&
          (legacyMeta.favorites.length > 0 || legacyMeta.playlists.length > 0)
        ) {
          applyMeta(legacyMeta);
          void saveMeta();
        } else {
          applyMeta(remoteMeta);
          void writeOfflineValue(account.id, "library-meta", remoteMeta).catch((error: unknown) =>
            console.warn("Could not persist the offline library metadata.", error));
        }
      } catch (error) {
        if (!cancelled) {
          if (!navigator.onLine && !loadedAccountRef.current) {
            try {
              const accountId = localStorage.getItem(OFFLINE_ACCOUNT);
              const key = localStorage.getItem(B2_CACHE_SESSION);
              if (!accountId || !key) throw new Error("No verified offline account is available.");
              const saved = await readOfflineTracks(accountId);
              if (!saved.length) throw new Error("No downloaded songs are available for this account.");
              const offlineTracks = saved.map((record): TrackRecord => {
                const audioUrl = URL.createObjectURL(record.audio);
                offlineObjectUrlsRef.current.add(audioUrl);
                const fallback = generateAura(`${record.artist}|${record.album}|${record.title}`);
                const coverUrl = record.cover ? URL.createObjectURL(record.cover) : fallback;
                if (record.cover) offlineObjectUrlsRef.current.add(coverUrl);
                return { id: record.trackId, title: record.title, artist: record.artist, album: record.album,
                  duration: record.duration, coverUrl, remoteCoverUrl: fallback, streamUrl: "", offlineUrl: audioUrl,
                  offline: true, favorite: false, customLyrics: record.customLyrics };
              });
              if (cancelled) return;
              setTracks(offlineTracks);
              setProfile({ id: accountId, username: "Offline account", email: null, has_password: false,
                google_linked: false, google_oauth_enabled: false, created_at: 0, photo_url: null, track_count: offlineTracks.length });
              loadedAccountRef.current = accountId;
              const savedMeta = await readOfflineValue<LibraryMeta>(accountId, "library-meta");
              baselineRef.current = savedMeta ?? { favorites: [], playlists: [] };
              applyMeta(baselineRef.current);
              setView("offline");
              setLoadError(null);
            } catch (offlineError) {
              setLoadError(translateError(offlineError instanceof Error ? offlineError.message : "", "Could not load your library."));
            }
          } else if (loadedAccountRef.current) notify(t("Could not refresh. Showing your saved library."));
          else setLoadError(translateError(error instanceof Error ? error.message : "", "Could not load your library."));
        }
      } finally {
        inFlight = false;
        if (!cancelled) {
          setLoading(false);
          setPullRefreshing(false);
          setPullDistance(0);
        }
      }
    }
    const handleRefresh = () => {
      setOffline(false);
      void loadLibrary();
    };
    const handleOffline = () => {
      setOffline(true);
      if (loadedAccountRef.current) {
        // Keep the already-loaded library usable; only remote refreshes are unavailable.
        setLoadError(null);
      } else {
        setLoading(false);
        setLoadError(t("You are offline. Check your internet connection and try again."));
      }
    };
    const backgroundRefresh = () => {
      if (document.visibilityState === "visible" && Date.now() - lastRefresh > 30_000) void loadLibrary();
    };
    window.addEventListener("vervfy:refresh", handleRefresh);
    window.addEventListener("focus", backgroundRefresh);
    window.addEventListener("online", handleRefresh);
    window.addEventListener("offline", handleOffline);
    document.addEventListener("visibilitychange", backgroundRefresh);
    void loadLibrary();
    return () => {
      cancelled = true;
      window.removeEventListener(SESSION_ENDED, onSessionEnd);
      window.removeEventListener("vervfy:refresh", handleRefresh);
      window.removeEventListener("focus", backgroundRefresh);
      window.removeEventListener("online", handleRefresh);
      window.removeEventListener("offline", handleOffline);
      document.removeEventListener("visibilitychange", backgroundRefresh);
    };
  }, [applyMeta, notify, saveMeta, setLibraryMeta, setQueue, setTracks, setView, t, translateError]);

  useEffect(() => {
    if (!audioElement) return;
    const updatePosition = () => {
      setCurrentTime(audioElement.currentTime || 0);
      const nextDuration = Number.isFinite(audioElement.duration)
        ? audioElement.duration
        : 0;
      setDuration((currentDuration) =>
        currentDuration === nextDuration ? currentDuration : nextDuration,
      );
    };
    audioElement.addEventListener("timeupdate", updatePosition);
    audioElement.addEventListener("loadedmetadata", updatePosition);
    audioElement.addEventListener("durationchange", updatePosition);
    audioElement.addEventListener("seeked", updatePosition);
    updatePosition();
    return () => {
      audioElement.removeEventListener("timeupdate", updatePosition);
      audioElement.removeEventListener("loadedmetadata", updatePosition);
      audioElement.removeEventListener("durationchange", updatePosition);
      audioElement.removeEventListener("seeked", updatePosition);
    };
  }, [audioElement]);

  useEffect(() => {
    const audio = usePlayerStore.getState().audioElement;
    if (!audio) return;
    const controller = getPlaybackController();
    if (controller) controller.setVolume(volume, muted);
    else {
      audio.volume = volume;
      audio.muted = muted;
    }
  }, [audioElement, muted, volume]);

  useEffect(
    () => () => {
      if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
      offlineObjectUrlsRef.current.forEach((url) => URL.revokeObjectURL(url));
      offlineObjectUrlsRef.current.clear();
    },
    [],
  );

  const toggleFavoriteFor = useCallback((track: TrackRecord) => {
    toggleFavorite(track.id);
    void saveMeta();
  }, [saveMeta, toggleFavorite]);

  function createOrRenamePlaylist(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = playlistName.trim();
    if (!name) {
      setPlaylistNameError(true);
      playlistNameInputRef.current?.focus();
      return;
    }
    setPlaylistNameError(false);
    const state = usePlayerStore.getState();
    let nextPlaylists: PlaylistRecord[];
    if (playlistModal?.playlist) {
      nextPlaylists = state.playlists.map((playlist) =>
        playlist.id === playlistModal.playlist?.id ? { ...playlist, name } : playlist,
      );
      notify(t("Renamed playlist to “{name}”.").replace("{name}", name));
    } else {
      const playlist: PlaylistRecord = {
        id: crypto.randomUUID().replaceAll("-", ""),
        name,
        trackIds: playlistModal?.trackId ? [playlistModal.trackId] : [],
      };
      nextPlaylists = [...state.playlists, playlist];
      setView(`playlist:${playlist.id}`);
      notify(t("Created “{name}”.").replace("{name}", name));
    }
    setPlaylists(nextPlaylists);
    setPlaylistModal(null);
    setPlaylistName("");
    void saveMeta();
  }

  function addTrackToPlaylist(playlistId: string, trackId: string) {
    const state = usePlayerStore.getState();
    const playlist = state.playlists.find((item) => item.id === playlistId);
    if (!playlist || playlist.trackIds.includes(trackId)) return;
    setPlaylists(
      state.playlists.map((item) =>
        item.id === playlistId ? { ...item, trackIds: [...item.trackIds, trackId] } : item,
      ),
    );
    void saveMeta();
  }

  async function toggleOfflineDownload(track: TrackRecord) {
    if (sessionEndedRef.current) return;
    if (!profile?.id) {
      notify(t("Your account is still loading. Try again shortly."));
      return;
    }
    setTrackMenu(null);
    setOfflinePendingId(track.id);
    try {
      if (track.offlineUrl) {
        await deleteOfflineTrack(profile.id, track.id);
        const state = usePlayerStore.getState();
        setTracks(
          state.tracks.map((item) =>
            item.id === track.id
              ? {
                  ...item,
                  offline: false,
                  offlineUrl: null,
                  coverUrl: item.remoteCoverUrl ?? item.coverUrl,
                }
              : item,
          ),
        );
        notify(t("Removed “{name}” from offline storage.").replace("{name}", track.title));
        return;
      }

      const downloadLease = track.leaseUrl ? new AudioLease(track.leaseUrl, "offline") : null;
      let source: string;
      let sourceProvider: "b2" | "supabase" = "supabase";
      try {
        source = downloadLease ? await downloadLease.source() : track.streamUrl;
        sourceProvider = downloadLease?.provider ?? "supabase";
      }
      finally { downloadLease?.dispose(); }
      const cacheKey = localStorage.getItem(B2_CACHE_SESSION) ||
        crypto.randomUUID() + "." + btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32))));
      localStorage.setItem(B2_CACHE_SESSION, cacheKey);
      const b2Session = cacheKey.split(".")[0];
      if (sessionEndedRef.current) return;
      downloadAbortRef.current ??= new AbortController();
      const audioResponse = await expectOk(await apiFetch(source, {
        cache: "no-store", signal: downloadAbortRef.current.signal,
      }));
      const audio = await audioResponse.blob();
      if (!audio.size) throw new Error("The downloaded track was empty.");
      if (sourceProvider === "b2") {
        const expectedDigest = audioResponse.headers.get("X-Content-SHA256");
        if (!expectedDigest || !/^[0-9a-f]{64}$/.test(expectedDigest)) {
          throw new Error("The offline audio could not be verified.");
        }
        const digest = await crypto.subtle.digest("SHA-256", await audio.arrayBuffer());
        const actualDigest = Array.from(new Uint8Array(digest), (byte) =>
          byte.toString(16).padStart(2, "0"),
        ).join("");
        if (actualDigest !== expectedDigest || actualDigest !== track.id) {
          throw new Error("The downloaded audio failed its integrity check.");
        }
      }

      let cover: Blob | null = null;
      if (track.remoteCoverUrl?.startsWith("/api/tracks/")) {
        const coverResponse = await apiFetch(track.remoteCoverUrl, { cache: "no-store", signal: downloadAbortRef.current.signal });
        if (coverResponse.ok) cover = await coverResponse.blob();
        else console.warn(`Could not save the cover for “${track.title}” offline.`);
      }

      if (sessionEndedRef.current) return;
      await writeOfflineTrack({
        id: `${profile.id}:${track.id}`,
        accountId: profile.id,
        b2Session,
        trackId: track.id,
        title: track.title,
        artist: track.artist,
        album: track.album,
        duration: track.duration,
        customLyrics: track.customLyrics ?? null,
        audio,
        cover,
        dateAdded: Date.now(),
      });
      if (sessionEndedRef.current) return;
      const offlineUrl = URL.createObjectURL(audio);
      offlineObjectUrlsRef.current.add(offlineUrl);
      let coverUrl: string | undefined;
      if (cover) {
        coverUrl = URL.createObjectURL(cover);
        offlineObjectUrlsRef.current.add(coverUrl);
      }
      const state = usePlayerStore.getState();
      setTracks(
        state.tracks.map((item) =>
          item.id === track.id
            ? { ...item, offline: true, offlineUrl, ...(coverUrl ? { coverUrl } : {}) }
            : item,
        ),
      );
      notify(t("Downloaded “{name}” for offline listening.").replace("{name}", track.title));
    } catch (error) {
      if (sessionEndedRef.current) return;
      console.error("Could not save the offline track.", error);
      notify(translateError(error instanceof Error ? error.message : "", "Could not save this track offline."));
    } finally {
      setOfflinePendingId(null);
    }
  }

  function removeTrack(track: TrackRecord) {
    setTrackMenu(null);
    removals.stage(`track:${track.id}`, track.title, () => commitRemoveTrack(track));
  }

  async function commitRemoveTrack(track: TrackRecord) {
    setTrackMenu(null);
    try {
      await expectOk(
        await apiFetch(
          `/api/tracks/${encodeURIComponent(track.id)}`,
          { method: "DELETE", keepalive: true },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
    } catch (error) {
      notify(translateError(error instanceof Error ? error.message : "", "Could not remove the track."));
      return;
    }

    librarySnapshot = null;
    const state = usePlayerStore.getState();
    const activeId = state.queue[state.queueIndex] ?? null;
    const nextTracks = state.tracks.filter((item) => item.id !== track.id);
    const nextPlaylists = state.playlists.map((playlist) => ({
      ...playlist,
      trackIds: playlist.trackIds.filter((id) => id !== track.id),
    }));
    const nextQueue = state.queue.filter((id) => id !== track.id);
    setTracks(nextTracks);
    setPlaylists(nextPlaylists);

    if (activeId === track.id) {
      if (nextQueue.length) {
        const nextIndex = Math.min(state.queueIndex, nextQueue.length - 1);
        setQueue(nextQueue, nextIndex);
        startTrack(nextQueue[nextIndex]);
      } else {
        getPlaybackController()?.stop();
        setQueue([], -1);
        setPlaying(false);
        setPlaybackStatus("paused");
      }
    } else {
      setQueue(nextQueue, activeId ? nextQueue.indexOf(activeId) : -1);
    }

    let offlineCleanupFailed = false;
    if (profile?.id) {
      try {
        await deleteOfflineTrack(profile.id, track.id);
      } catch (error) {
        offlineCleanupFailed = true;
        console.error("Could not remove the local offline copy.", error);
      }
    }
    void saveMeta();
    notify(
      offlineCleanupFailed
        ? t("Removed “{name}” from your library, but its local offline copy could not be cleared.").replace("{name}", track.title)
        : t("Removed “{name}” from your library.").replace("{name}", track.title),
    );
  }

  function removeTrackFromPlaylist(playlistId: string, track: TrackRecord) {
    const state = usePlayerStore.getState();
    const playlist = state.playlists.find((item) => item.id === playlistId);
    if (!playlist || !playlist.trackIds.includes(track.id)) return;
    setPlaylists(
      state.playlists.map((item) =>
        item.id === playlistId
          ? { ...item, trackIds: item.trackIds.filter((id) => id !== track.id) }
          : item,
      ),
    );
    setTrackMenu(null);
    void saveMeta();
    notify(t("Removed “{track}” from “{playlist}”.").replace("{track}", track.title).replace("{playlist}", playlist.name));
  }

  const openArtist = useCallback((name: string) => {
    setTrackMenu(null);
    setExpandedPlayerOpen(false);
    setLyricsOpen(false);
    setView(`artist:${encodeURIComponent(name)}`);
  }, [setView]);

  function openExpandedPlayer(trigger?: HTMLElement | null) {
    const activeElement = document.activeElement;
    expandedPlayerReturnFocusRef.current =
      trigger ??
      (activeElement instanceof HTMLElement ? activeElement : null);
    setExpandedPlayerOpen(true);
  }

  async function shareTrack(track: TrackRecord) {
    const text = `${track.title} · ${track.artist}`;
    if (navigator.share) {
      try {
        await navigator.share({ title: track.title, text });
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") return;
        notify(t("Could not share this song."));
      }
      return;
    }
    try {
      await navigator.clipboard.writeText(`${text}\n${window.location.href}`);
      notify(t("Song details copied to clipboard."));
    } catch {
      notify(t("Sharing is not available in this browser."));
    }
    setTrackMenu(null);
  }

  const addToQueue = useCallback((track: TrackRecord, playImmediatelyAfterCurrent = false) => {
    const state = usePlayerStore.getState();
    const nextQueue = [...state.queue];
    if (playImmediatelyAfterCurrent) {
      const insertAt = state.queueIndex < 0 ? nextQueue.length : state.queueIndex + 1;
      nextQueue.splice(insertAt, 0, track.id);
      setQueue(nextQueue, state.queueIndex < 0 ? 0 : state.queueIndex);
      notify(t("“{name}” will play next.").replace("{name}", track.title));
    } else {
      nextQueue.push(track.id);
      setQueue(nextQueue, state.queueIndex < 0 ? 0 : state.queueIndex);
      notify(t("Added “{name}” to the queue.").replace("{name}", track.title));
    }
  }, [notify, setQueue, t]);

  function seekTo(time: number) {
    const audio = usePlayerStore.getState().audioElement;
    if (!audio || !duration) return;
    const position = Math.max(0, Math.min(duration, time));
    const controller = getPlaybackController();
    if (controller) controller.seekTo(position);
    else audio.currentTime = position;
    setCurrentTime(audio.currentTime);
  }

  function updateVolume(event: ReactMouseEvent<HTMLDivElement>) {
    const rect = event.currentTarget.getBoundingClientRect();
    const nextVolume = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    setPlayerVolume(nextVolume);
  }

  function setPlayerVolume(nextVolume: number) {
    const audio = usePlayerStore.getState().audioElement;
    setVolume(nextVolume);
    setMuted(nextVolume === 0);
    getPlaybackController()?.setVolume(nextVolume, nextVolume === 0);
    if (audio && !getPlaybackController()) {
      audio.volume = nextVolume;
      audio.muted = nextVolume === 0;
    }
  }

  function toggleShuffle() {
    setShuffle(!shuffle);
    getPlaybackController()?.clearShuffleHistory();
    notify(t(!shuffle ? "Shuffle on" : "Shuffle off"));
  }

  function togglePlayerShuffle() {
    if (isRemotePlayback && connectState.ownerDeviceId) {
      sendActiveConnectCommand("shuffle", connectState.ownerDeviceId, undefined, undefined, !playerShuffle);
      return;
    }
    toggleShuffle();
  }

  function toggleRepeat() {
    const next = repeat === "off" ? "all" : repeat === "all" ? "one" : "off";
    setRepeat(next);
    notify(t(next === "off" ? "Repeat: off" : next === "all" ? "Repeat: all" : "Repeat: one"));
  }

  function reorderQueue(fromIndex: number, targetIndex: number) {
    const state = usePlayerStore.getState();
    const next = moveQueueEntry(state.queue, state.queueIndex, fromIndex, targetIndex);
    if (next.queue !== state.queue) setQueue(next.queue, next.queueIndex);
  }

  function removeFromQueue(index: number) {
    const state = usePlayerStore.getState();
    const nextQueue = [...state.queue];
    nextQueue.splice(index, 1);
    let nextIndex = state.queueIndex;
    if (index < nextIndex) nextIndex -= 1;
    else if (index === nextIndex) {
      if (nextQueue.length === 0) {
        audioElement?.pause();
        nextIndex = -1;
      } else {
        nextIndex = Math.min(index, nextQueue.length - 1);
        startTrack(nextQueue[nextIndex]);
      }
    }
    setQueue(nextQueue, nextIndex);
  }

  const count = view === "playlists"
    ? filteredPlaylists.length
    : view === "artists"
      ? new Set(tracks.flatMap(artistNames)).size
      : visibleTracks.length;
  const playlistCoverTracks = (playlist: PlaylistRecord) =>
    playlist.trackIds
      .map((trackId) => tracksById.get(trackId))
      .filter((track): track is TrackRecord => Boolean(track))
      .slice(0, 4);
  const playlistViewCovers = playlistForView
    ? playlistCoverTracks(playlistForView)
    : [];
  const filteredQueueTracks = tracks.filter((track) =>
    `${track.title} ${track.artist}`.toLowerCase().includes(queueSearch.trim().toLowerCase()),
  );
  const playlistTarget = playlists.find((playlist) => playlist.id === playlistAddTarget);
  const tracksAvailableToAdd = playlistTarget
    ? tracks.filter((track) => !playlistTarget.trackIds.includes(track.id))
    : [];
  const filteredTracksAvailableToAdd = tracksAvailableToAdd.filter((track) =>
    `${track.title} ${track.artist} ${track.album}`
      .toLocaleLowerCase()
      .includes(playlistAddSearch.trim().toLocaleLowerCase()),
  );

  function openPlaylistAdd(playlistId: string) {
    setPlaylistAddSearch("");
    setPlaylistAddTarget(playlistId);
  }

  const toggleTrackMenu = useCallback((track: TrackRecord, event: ReactMouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    const anchor = event.currentTarget;
    setTrackMenu((current) =>
      current?.trackId === track.id
        ? null
        : { trackId: track.id, anchor },
    );
  }, []);

  const renderTrack = useCallback((
    track: TrackRecord,
    index: number,
    playList: TrackRecord[] = visibleTracks,
  ) => {
    const playing = activeTrackId === track.id;
    if (listMode === "grid") {
      return (
        <article
          className={`card${playing ? " playing" : ""}`}
          key={track.id}
          onClick={() => playFromList(playList, track.id)}
        >
          <button className="card-art" type="button" aria-label={`Play ${track.title}`} onClick={(event) => { event.stopPropagation(); playFromList(playList, track.id); }}>
            <TrackImage track={track} thumbnail />
            <span className="card-play" aria-hidden="true"><Icon name="play" /></span>
          </button>
          <button
            className="card-queue"
            type="button"
            title={t("Add to queue")}
            aria-label={t("Add to queue")}
            onClick={(event) => {
              event.stopPropagation();
              addToQueue(track);
            }}
          >
            <Icon name="queue" />
          </button>
          <button
            className={`card-fav${track.favorite ? " on" : ""}`}
            type="button"
            title={t(track.favorite ? "Remove favorite" : "Favorite")}
            aria-label={t(track.favorite ? "Remove favorite" : "Favorite")}
            onClick={(event) => {
              event.stopPropagation();
              toggleFavoriteFor(track);
            }}
          >
            <Icon name="heart" />
          </button>
          <button
            className="card-menu"
            type="button"
            title={t("More options")}
            aria-label={`${t("More options for")} ${track.title}`}
            aria-haspopup="menu"
            aria-expanded={false}
            data-track-menu-trigger
            data-track-id={track.id}
            onClick={(event) => {
              event.stopPropagation();
              toggleTrackMenu(track, event);
            }}
          >
            <Icon name="more" />
          </button>
          <div className="card-title">{track.title}</div>
          <div className="card-sub">
            {artistNames(track).map((name, artistIndex) => (
              <Fragment key={name}>
                {artistIndex > 0 ? <span className="artist-sep">, </span> : null}
                <button
                  className="artist-link"
                  type="button"
                  onClick={(event) => {
                    event.stopPropagation();
                    openArtist(name);
                  }}
                >
                  {name}
                </button>
              </Fragment>
            ))}
          </div>
        </article>
      );
    }

    return (
      <div className={`row${playing ? " playing" : ""}`} key={track.id}>
        <div className="row-idx">
          <span className="num">{index + 1}</span>
          <button className="play-mini" type="button" aria-label={`Play ${track.title}`} onClick={() => playFromList(playList, track.id)}>
            <Icon name="play" />
          </button>
          <span className="bars"><span /><span /><span /></span>
        </div>
        <div className="row-title-wrap">
          <TrackImage track={track} className="row-art" thumbnail />
          <span className="row-title-stack">
            <button className="row-title" type="button" onClick={() => playFromList(playList, track.id)}>{track.title}</button>
            <span className="row-meta"><span className="row-artist">
              {artistNames(track).map((name, artistIndex) => (
                <Fragment key={name}>
                  {artistIndex > 0 ? <span className="artist-sep">, </span> : null}
                  <button className="artist-link" type="button" onClick={() => openArtist(name)}>
                    {name}
                  </button>
                </Fragment>
              ))}
            </span></span>
          </span>
        </div>
        <div className="row-album-cell">{track.album}</div>
        <div className="row-time">{track.duration ? formatTime(track.duration) : "--:--"}</div>
        <div className="row-actions">
          <button type="button" title={t("Add to queue")} aria-label={t("Add to queue")} onClick={(event) => { event.stopPropagation(); addToQueue(track); }}><Icon name="queue" /></button>
          <button type="button" className={track.favorite ? "fav-on" : ""} title={t(track.favorite ? "Remove favorite" : "Favorite")} aria-label={t(track.favorite ? "Remove favorite" : "Favorite")} aria-pressed={track.favorite} onClick={(event) => { event.stopPropagation(); toggleFavoriteFor(track); }}><Icon name="heart" /></button>
          <button
            type="button"
            title={t("More options")}
            aria-label={`${t("More options for")} ${track.title}`}
            aria-haspopup="menu"
            aria-expanded={false}
            data-track-menu-trigger
            data-track-id={track.id}
            onClick={(event) => toggleTrackMenu(track, event)}
          ><Icon name="more" /></button>
        </div>
      </div>
    );
  }, [
    activeTrackId,
    addToQueue,
    listMode,
    openArtist,
    playFromList,
    t,
    toggleFavoriteFor,
    toggleTrackMenu,
    visibleTracks,
  ]);
  const renderedTracks = useMemo(
    () => visibleTracks.map((track, index) => renderTrack(track, index)),
    [renderTrack, visibleTracks],
  );
  const activeTrackMenuButtonRef = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    activeTrackMenuButtonRef.current?.setAttribute("aria-expanded", "false");
    activeTrackMenuButtonRef.current = trackMenu?.anchor ?? null;
    activeTrackMenuButtonRef.current?.setAttribute("aria-expanded", "true");
  }, [renderedTracks, trackMenu]);

  const renderEmptyState = () => {
    if (search.trim()) {
      return (
        <div className="empty">
          <div className="empty-orb" />
          <h3>{t("No matches for")} “{search.trim()}”</h3>
          <p>{t("Try another title, artist, or album name.")}</p>
          <button className="btn" type="button" onClick={() => setSearch("")}>{t("Clear search")}</button>
        </div>
      );
    }
    if (playlistForView) {
      return (
        <div className="empty playlist-track-empty">
          <div className="empty-orb" />
          <h3>{t("This playlist is empty")}</h3>
          <p>{tracks.length ? t("Add songs from your library to start building it.") : t("Add music to your library, then come back to build this playlist.")}</p>
          {tracks.length ? (
            <button className="btn btn-primary" type="button" onClick={() => openPlaylistAdd(playlistForView.id)}>{t("Add from library")}</button>
          ) : (
            <button className="btn btn-primary" type="button" onClick={() => fileInputRef.current?.click()}>{t("Add music")}</button>
          )}
        </div>
      );
    }
    if (view === "offline") {
      return (
        <div className="empty">
          <div className="empty-orb"><Icon name="offline" /></div>
          <h3>{t("No offline songs yet")}</h3>
          <p>{t("Download songs from the library menu to listen without an internet connection.")}</p>
          <button className="btn btn-primary" type="button" onClick={() => setView("library")}>{t("Browse library")}</button>
        </div>
      );
    }
    if (tracks.length === 0) {
      return (
        <div className="empty">
          <div className="empty-orb" />
          <h3>{t("Your library is empty")}</h3>
          <p>{t("Add songs or a folder. Vervfy saves them to your account so they are available on your other devices.")}</p>
          <div style={{ display: "flex", gap: 10, flexWrap: "wrap", justifyContent: "center", marginTop: 6 }}>
            <button className="btn btn-primary" type="button" onClick={() => fileInputRef.current?.click()}>{t("Add music")}</button>
            <button className="btn" type="button" onClick={() => folderInputRef.current?.click()}>{t("Add folder")}</button>
          </div>
        </div>
      );
    }
    if (view === "favorites" && !tracks.some((track) => track.favorite)) {
      return (
        <div className="empty">
          <div className="empty-orb" />
          <h3>{t("No favorites yet")}</h3>
          <p>{t("Use the heart on any song to keep it close. Your favorites sync with your account.")}</p>
        </div>
      );
    }
    return (
      <div className="empty">
        <div className="empty-orb" />
        <h3>{t("Nothing here yet")}</h3>
        <p>{t("Your library will show up here when you add music.")}</p>
      </div>
    );
  };

  const resetPullGesture = () => {
    pullStartRef.current = null;
    pullDistanceRef.current = 0;
    setPullDistance(0);
  };

  const handleContentTouchStart = (event: ReactTouchEvent<HTMLDivElement>) => {
    if (
      loading ||
      pullRefreshing ||
      "__vervfyNativeShell" in window ||
      event.touches.length !== 1 ||
      event.currentTarget.scrollTop > 0
    ) {
      return;
    }
    const touch = event.touches.item(0);
    if (!touch) return;
    pullStartRef.current = { x: touch.clientX, y: touch.clientY };
  };

  const handleContentTouchMove = (event: ReactTouchEvent<HTMLDivElement>) => {
    const start = pullStartRef.current;
    const touch = event.touches.item(0);
    if (!start || !touch || event.touches.length !== 1) return;
    const deltaX = touch.clientX - start.x;
    const deltaY = touch.clientY - start.y;
    if (
      event.currentTarget.scrollTop > 0 ||
      deltaY <= 0 ||
      (Math.abs(deltaX) > 10 && Math.abs(deltaX) > deltaY)
    ) {
      resetPullGesture();
      return;
    }
    pullDistanceRef.current = deltaY;
    setPullDistance(Math.min(deltaY * 0.5, 56));
  };

  const handleContentTouchEnd = () => {
    const shouldRefresh = pullDistanceRef.current >= 96;
    pullStartRef.current = null;
    pullDistanceRef.current = 0;
    if (!shouldRefresh) {
      setPullDistance(0);
      return;
    }
    setPullRefreshing(true);
    setPullDistance(56);
    window.dispatchEvent(new Event("vervfy:refresh"));
  };

  const expandedPlayer = expandedPlayerOpen && playerTrack && typeof document !== "undefined"
    ? createPortal(
        <Modal open onDismiss={() => setExpandedPlayerOpen(false)}
          className="mobile-player open"
          data-playback-status={isRemotePlayback ? (connectState.playing ? "playing" : "paused") : playbackStatus}
          role="dialog"
          aria-modal="true"
          aria-label={t("Now playing")}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.stopPropagation();
              setExpandedPlayerOpen(false);
            }
          }}
        >
          <div
            className="mobile-player-bg"
            style={{ backgroundImage: `url("${playerTrack.coverUrl}")` }}
            aria-hidden="true"
          />
          <header className="mobile-player-head sheet-drag-handle" {...playerSwipe}>
            <button
              className="mobile-player-icon"
              type="button"
              aria-label={t("Close player")}
              ref={expandedPlayerCloseRef}
              onClick={() => setExpandedPlayerOpen(false)}
            >
              <Icon name="close" />
            </button>
            <div className="mobile-player-context">
              <span>{t("PLAYING FROM")}</span>
              <strong>{isRemotePlayback ? remotePlaybackLabel : t(viewName(playingFromView ?? view, playlists))}</strong>
            </div>
            <button
              className="mobile-player-icon"
              type="button"
              aria-label={`${t("More options for")} ${playerTrack.title}`}
              aria-haspopup="menu"
              data-track-menu-trigger
              ref={mobilePlayerMenuButtonRef}
              onClick={(event) => toggleTrackMenu(playerTrack, event)}
            >
              <Icon name="more" />
            </button>
          </header>
          <main className="mobile-player-scroll">
            <div className="mobile-player-art">
              <TrackImage track={playerTrack} />
            </div>
            <section className="mobile-player-info">
              <div className="mobile-player-title-row">
                <div>
                  <h2>{playerTrack.title}</h2>
                  <p>
                    {artistNames(playerTrack).map((name, index) => (
                      <Fragment key={name}>
                        {index > 0 ? <span className="artist-sep">, </span> : null}
                        <button className="artist-link" type="button" onClick={() => openArtist(name)}>
                          {name}
                        </button>
                      </Fragment>
                    ))}
                  </p>
                </div>
                <button
                  className={`mobile-player-fav${playerTrack.favorite ? " on" : ""}`}
                  type="button"
                  aria-label={t(playerTrack.favorite ? "Remove favorite" : "Favorite")}
                  aria-pressed={playerTrack.favorite}
                  onClick={() => toggleFavoriteFor(playerTrack)}
                >
                  <Icon name="heart" />
                </button>
              </div>
              <PlaybackSeek
                audioElement={audioElement}
                trackId={playerTrack.id}
                duration={isRemotePlayback ? playerDuration : duration}
                onSeek={isRemotePlayback
                  ? (time) => {
                      if (connectState.ownerDeviceId) sendActiveConnectCommand("seek", connectState.ownerDeviceId, time);
                    }
                  : seekTo}
                onResume={togglePlayback}
                variant="mobile"
                {...(isRemotePlayback ? { currentTime: playerPosition, isPlaying: playerIsPlaying } : {})}
              />
              <div className="mobile-transport">
                <button
                  className={`mobile-control${playerShuffle ? " on" : ""}`}
                  type="button"
                  aria-label={t("Shuffle")}
                  aria-pressed={playerShuffle}
                  onClick={togglePlayerShuffle}
                ><Icon name="shuffle" /></button>
                <button className="mobile-control" type="button" aria-label={t("Previous track")} onClick={() => isRemotePlayback && connectState.ownerDeviceId ? sendActiveConnectCommand("previous", connectState.ownerDeviceId) : playPrevious()}>
                  <Icon name="prev" />
                </button>
                <button
                  className="mobile-play"
                  type="button"
                  aria-label={t(playerIsPlaying ? "Pause" : "Play")}
                  aria-busy={!isRemotePlayback && playbackStatus === "buffering"}
                  title={!isRemotePlayback && playbackStatus === "failed" ? t("Playback failed. Press play to retry.") : undefined}
                  onClick={() => isRemotePlayback && connectState.ownerDeviceId ? sendActiveConnectCommand(playerIsPlaying ? "pause" : "play", connectState.ownerDeviceId) : togglePlayback()}
                >
                  <Icon name={playerIsPlaying ? "pause" : "play"} />
                </button>
                <button className="mobile-control" type="button" aria-label={t("Next track")} onClick={() => isRemotePlayback && connectState.ownerDeviceId ? sendActiveConnectCommand("next", connectState.ownerDeviceId) : playNext(false)}>
                  <Icon name="next" />
                </button>
                <button
                  className={`mobile-control${playerRepeat !== "off" ? " on" : ""}`}
                  type="button"
                  aria-label={t(`Repeat: ${playerRepeat}`)}
                  aria-pressed={playerRepeat !== "off"}
                  onClick={() => {
                    if (!isRemotePlayback || !connectState.ownerDeviceId) { toggleRepeat(); return; }
                    const next = playerRepeat === "off" ? "all" : playerRepeat === "all" ? "one" : "off";
                    sendActiveConnectCommand("repeat", connectState.ownerDeviceId, undefined, next);
                  }}
                ><Icon name="repeat" />{playerRepeat === "one" ? <small>1</small> : null}</button>
              </div>
              <button
                className="mobile-lyrics-preview"
                type="button"
                aria-label={t("Open full lyrics")}
                onClick={() => {
                  setExpandedPlayerOpen(false);
                  setLyricsOpen(true);
                }}
              >
                <span className="mobile-lyrics-heading">
                  <span>{t("Lyrics")}</span>
                  <span>
                    {previewLines?.length
                      ? t("Synced to playback")
                      : previewLyrics?.text
                          ? t("Plain lyrics")
                          : t("Open full lyrics")}
                  </span>
                </span>
                {previewLines?.length ? (
                  <p aria-live="polite">
                    <span className="lyric-active">
                      {previewLines[previewCurrentLineIndex]?.text}
                    </span>
                    {previewLines[previewNextLineIndex] ? (
                      <span className="lyric-next">
                        {previewLines[previewNextLineIndex].text}
                      </span>
                    ) : null}
                  </p>
                ) : previewLyrics?.text ? (
                  <p>{previewLyrics.text.split(/\r?\n/).filter(Boolean).slice(0, 2).join("\n")}</p>
                ) : (
                  <p>
                    {lyricsLookupFailedTrackId === playerTrack.id
                      ? t("Couldn't load lyrics. Tap to retry.")
                      : cachedLyrics?.source === "none"
                        ? t("No lyrics found for this track.")
                        : cachedLyrics?.source === "disabled"
                          ? t("Paste your own lyrics.")
                        : t("Finding lyrics…")}
                  </p>
                )}
              </button>
              <div className="mobile-secondary-actions">
                <button
                  className="mobile-secondary"
                  type="button"
                  onClick={() => {
                    setExpandedPlayerOpen(false);
                    setLyricsOpen(true);
                  }}
                ><span aria-hidden="true">♫</span><span>{t("Lyrics")}</span></button>
                <button
                  className="mobile-secondary"
                  type="button"
                  aria-pressed={queueOpen}
                  onClick={() => {
                    setExpandedPlayerOpen(false);
                    setQueueOpen(true);
                  }}
                ><Icon name="queue" /><span>{t("Queue")}</span></button>
              </div>
            </section>
          </main>
        </Modal>,
        document.body,
      )
    : null;

  return (
    <ArtworkAccountContext.Provider value={profile?.id ?? null}>
      <LiquidGlass />
      <div id="app">
      {!loading && profile && listeningSummary?.accountId === profile.id && listeningSummary.monthlyRecord ? <MonthlyRecordPopup key={`${profile.id}:${listeningSummary.monthlyRecord.monthStart}`} accountId={profile.id} record={listeningSummary.monthlyRecord} onViewRecap={() => setView("recap")} /> : null}
      <div className="shell" onDragEnter={(event) => {
        if (Array.from(event.dataTransfer.types).includes("Files")) setIsDraggingFiles(true);
      }} onDragOver={(event) => {
        if (Array.from(event.dataTransfer.types).includes("Files")) event.preventDefault();
      }} onDragLeave={(event) => {
        if (event.currentTarget === event.target) setIsDraggingFiles(false);
      }} onDrop={(event) => {
        if (!Array.from(event.dataTransfer.types).includes("Files")) return;
        event.preventDefault();
        setIsDraggingFiles(false);
        void uploadFiles(event.dataTransfer.files);
      }}>
        <nav className="rail" aria-label={t("Main navigation")}>
          <Link className="logo-mark" href="/" onClick={() => setView("library")}>
            <div className="logo-squircle"><img className="brand-logo" src="/gemini-svg.svg" alt="" /></div>
            <div className="logo-word">Vervfy</div>
          </Link>
          <button className={`rail-btn${view === "library" ? " active" : ""}`} type="button" data-view="library" data-tip={t("Library")} aria-label={t("Library")} aria-current={view === "library" ? "page" : undefined} onClick={() => setView("library")}><Icon name="library" /></button>
          <button className={`rail-btn${view === "offline" ? " active" : ""}`} type="button" data-view="offline" data-tip={t("Offline")} aria-label={t("Offline")} aria-current={view === "offline" ? "page" : undefined} onClick={() => setView("offline")}><Icon name="offline" /></button>
          <button className={`rail-btn${view === "playlists" || view.startsWith("playlist:") ? " active" : ""}`} type="button" data-view="playlists" data-tip={t("Playlists")} aria-label={t("Playlists")} aria-current={view === "playlists" || view.startsWith("playlist:") ? "page" : undefined} onClick={() => setView("playlists")}><Icon name="playlists" /></button>
          <button className={`rail-btn${view === "recap" ? " active" : ""}`} type="button" data-view="recap" data-tip={t("Recap")} aria-label={t("Recap")} aria-current={view === "recap" ? "page" : undefined} onClick={() => setView("recap")}><Icon name="clock" /></button>
          <button className={`rail-btn${view === "artists" || view.startsWith("artist:") ? " active" : ""}`} type="button" data-view="artists" data-tip={t("Artists")} aria-label={t("Artists")} aria-current={view === "artists" || view.startsWith("artist:") ? "page" : undefined} onClick={() => setView("artists")}><Icon name="artist" /></button>
          <button className={`rail-btn${view === "favorites" ? " active" : ""}`} type="button" data-view="favorites" data-tip={t("Favorites")} aria-label={t("Favorites")} aria-current={view === "favorites" ? "page" : undefined} onClick={() => setView("favorites")}><Icon name="heart" /></button>
          <button className={`rail-btn${view === "account" ? " active" : ""}`} type="button" data-view="account" data-tip={t("Account")} aria-label={t("Account")} aria-current={view === "account" ? "page" : undefined} onClick={() => setView("account")}><Icon name="account" /></button>
          <div className="rail-spacer" />
          <div className="rail-logout"><LogoutButton className="rail-btn rail-logout-button" ariaLabel="Log out"><Icon name="logout" /></LogoutButton></div>
          <button className="rail-btn rail-shortcuts-button" type="button" data-tip={t("Shortcuts (?)")} aria-label={t("Shortcuts")} onClick={() => setShortcutsOpen(true)}><Icon name="help" /></button>
          <button className="rail-btn rail-import-button" type="button" data-tip={t("Add music")} aria-label={t("Add music")} onClick={() => fileInputRef.current?.click()}><Icon name="import" /></button>
        </nav>

        <div className="main">
          <div className="topbar">
            <CommandMenu onPlay={(id) => playFromList(usePlayerStore.getState().tracks, id)} onUpload={() => fileInputRef.current?.click()} onShortcuts={() => setShortcutsOpen(true)} />
            <button className="home-profile-avatar" type="button" title={t("Account")} aria-label={t("Open account")} onClick={() => setView("account")}>
              {profile?.photo_url
                ? <img src={profile.photo_url} alt="" onError={() => setProfile((current) => current ? { ...current, photo_url: null } : null)} />
                : profile?.username.slice(0, 1).toUpperCase() ?? <Icon name="account" />}
            </button>
            <div className="topbar-id">
              <span className="view-title">{title}</span>
              <span className="view-count">{view !== "recap" && (tracks.length || view === "playlists" || view === "offline" || playlistForView) ? `· ${count}` : ""}</span>
            </div>
            <ConnectClientLifecycle />
            {view !== "account" && view !== "recap" ? (
              <div className="view-toggle" role="group" aria-label={t("View mode")}>
                <button type="button" className={listMode === "grid" ? "active" : ""} aria-pressed={listMode === "grid"} title={t("Grid view")} aria-label={t("Grid view")} onClick={() => setListMode("grid")}><Icon name="grid" /></button>
                <button type="button" className={listMode === "list" ? "active" : ""} aria-pressed={listMode === "list"} title={t("List view")} aria-label={t("List view")} onClick={() => setListMode("list")}><Icon name="list" /></button>
              </div>
            ) : null}
            {view !== "account" && view !== "recap" ? <label className="search-wrap">
              <Icon name="search" />
              <input aria-keyshortcuts="/" value={search} onChange={(event) => setSearch(event.target.value)} placeholder={t("Search")} autoComplete="off" aria-label={t(view === "playlists" ? "Search playlists" : "Search library")} />
              <span className="kbd">/</span>
            </label> : null}
            {view === "playlists" ? (
              <button className="btn btn-primary" type="button" onClick={() => { setPlaylistName(""); setPlaylistNameError(false); setPlaylistModal({}); }}>
                <Icon name="plus" /> {t("New playlist")}
              </button>
            ) : view === "account" || view === "recap" || view === "artists" || view.startsWith("artist:") || playlistForView ? null : (
              <button className="btn btn-primary" type="button" onClick={() => fileInputRef.current?.click()}>
                <Icon name="import" /> {t("Add music")}
              </button>
            )}
          </div>

          <div
            ref={contentRef}
            className="content"
            data-loaded={!loading && !loadError ? "true" : undefined}
            onTouchStart={handleContentTouchStart}
            onTouchMove={handleContentTouchMove}
            onTouchEnd={handleContentTouchEnd}
            onTouchCancel={resetPullGesture}
          >
            <div
              className={`pull-refresh-indicator${pullDistance > 0 || pullRefreshing ? " is-visible" : ""}`}
              style={{ transform: `translate(-50%, ${pullDistance - 42}px)` }}
              role="status"
              aria-live="polite"
              aria-atomic="true"
            >
              <span className={`pull-refresh-spinner${pullRefreshing ? " is-spinning" : ""}`} aria-hidden="true" />
              <span>
                {pullRefreshing
                  ? t("Refreshing…")
                  : pullDistance >= 48
                    ? t("Release to refresh")
                    : t("Pull to refresh")}
              </span>
            </div>
            {loading ? (
              <AppLoadingSkeleton
                view={view}
                listMode={listMode}
                label={t(
                  view === "account"
                    ? "Loading account…"
                    : view === "recap"
                      ? "Loading your listening history…"
                      : view.startsWith("artist:")
                        ? "Looking up artist details…"
                        : "Loading library",
                )}
              />
            ) : loadError ? (
              <div className="empty"><div className="empty-orb" /><h3>{offline ? t("You’re offline") : t("Music server unavailable")}</h3><p>{offline ? t("Vervfy is open, but there’s no internet connection. Your downloaded music remains available.") : loadError}</p><button className="btn btn-primary" type="button" onClick={() => window.dispatchEvent(new Event("vervfy:refresh"))}>{t("Try again")}</button></div>
            ) : (
              <>
                {view === "library" &&
                listeningSummary &&
                previousMonthSummary.playCount > 0 &&
                monthlyRecapSeenMonth !== previousMonthKey ? (
                  <section className="monthly-recap-prompt" role="status">
                    <div className="monthly-recap-copy">
                      <h2>{t("Your monthly recap is ready.")}</h2>
                      <p>
                        <strong>{recapPreviousMonthLabel}</strong>
                        {" · "}
                        {recapNumberFormatter.format(previousMonthSummary.playCount)}{" "}
                        {t("plays")}
                      </p>
                    </div>
                    <div className="monthly-recap-actions">
                      <button
                        className="btn btn-primary"
                        type="button"
                        onClick={() => {
                          acknowledgeMonthlyRecap();
                          setView("recap");
                        }}
                      >
                        {t("View recap")}
                      </button>
                      <button
                        className="icon-btn"
                        type="button"
                        aria-label={t("Dismiss recap notification")}
                        onClick={acknowledgeMonthlyRecap}
                      >
                        <Icon name="close" />
                      </button>
                    </div>
                  </section>
                ) : null}
                <div hidden={view !== "account"}>
                  <AccountSettings
                    active={view === "account"}
                    onToast={notify}
                    onPhotoChange={updateProfilePhoto}
                  />
                </div>
                <div hidden={view !== "artists" && !view.startsWith("artist:")}>
                  <ArtistExplorer
                    view={view}
                    accountId={profile?.id ?? ""}
                    search={search}
                    listMode={listMode}
                    renderTrack={renderTrack}
                    onPlay={(list, trackId) => {
                      const selectedTrack = trackId ?? list[0]?.id;
                      if (selectedTrack) playFromList(list, selectedTrack);
                    }}
                  />
                </div>
                {view === "account" || view === "artists" || view.startsWith("artist:") ? null : view === "recap" ? (
                  <div className="recap-page">
                    <div className="recap-overview">
                      <section className="recap-intro">
                        <h2>{t("Your listening, over time")}</h2>
                        <p>{t("Recaps only include listens recorded since listening history was added. Earlier plays aren't available.")}</p>
                      </section>
                      {canOpenYearlyRecap ? (
                        <button
                          className="recap-yearly-trigger"
                          type="button"
                          onClick={() => setYearlyRecapOpen(true)}
                          aria-haspopup="dialog"
                        >
                          <span>{t("Yearly recap")}</span>
                          <strong>{listeningSummary?.yearLabel}</strong>
                        </button>
                      ) : null}
                    </div>
                    {listeningError ? <p className="recap-notice" role="status">{t(listeningError)}</p> : null}
                    {listeningSummary ? (
                      <>
                        <div className="recap-periods">
                          <ListeningRecapCard
                            title={recapMonthLabel}
                            period={t("Monthly recap")}
                            summary={listeningSummary.month}
                            tracksById={tracksById}
                            onPlay={(track) => playFromList(tracks, track.id)}
                          />
                          <ListeningRecapCard
                            title={recapPreviousMonthLabel}
                            period={t("Last month")}
                            summary={previousMonthSummary}
                            tracksById={tracksById}
                            onPlay={(track) => playFromList(tracks, track.id)}
                          />
                        </div>
                        <section className="recap-rediscover">
                          <div className="recap-rediscover-heading">
                            <div className="recap-rediscover-copy">
                              <div className="recap-rediscover-title">
                                <h2>{t("Rediscover these songs")}</h2>
                                <span className="recap-rediscover-count">
                                  <strong>{recapNumberFormatter.format(rediscoveryTracks.length)}</strong> {t("songs")}
                                </span>
                              </div>
                              <p>{t("Last played more than 30 days ago.")}</p>
                            </div>
                            <div className="recap-rediscover-action">
                              <button
                                className="btn btn-primary"
                                type="button"
                                disabled={!rediscoveryTracks.length}
                                aria-describedby={
                                  rediscoveryTracks.length
                                    ? undefined
                                    : "recap-rediscover-disabled-reason"
                                }
                                onClick={createRediscoveryPlaylist}
                              >
                                <Icon name="plus" />
                                {t(hasRediscoveryPlaylist ? "Update Rediscover playlist" : "Create Rediscover playlist")}
                              </button>
                              {!rediscoveryTracks.length ? (
                                <p
                                  className="recap-disabled-hint"
                                  id="recap-rediscover-disabled-reason"
                                >
                                  {t("No songs have a recorded listen older than 30 days yet.")}
                                </p>
                              ) : null}
                            </div>
                          </div>
                          {rediscoveryTracks.length ? (
                            <div className="recap-top-tracks">
                              {rediscoveryTracks.slice(0, 12).map((track) => {
                                const lastPlayedAt = listeningSummary.lastPlayedAt[track.id];
                                if (lastPlayedAt === undefined) return null;
                                const lastPlayedLabel = t("Last played {date}").replace(
                                  "{date}",
                                  recapTrackDateFormatter.format(new Date(lastPlayedAt * 1000)),
                                );
                                return (
                                  <button
                                    className="recap-track recap-rediscover-track"
                                    key={track.id}
                                    type="button"
                                    onClick={() => playFromList(rediscoveryTracks, track.id)}
                                    aria-label={`${t("Play")} ${track.title}, ${lastPlayedLabel}`}
                                  >
                                    <TrackImage track={track} className="recap-art" thumbnail />
                                    <span className="recap-track-copy">
                                      <strong>{track.title}</strong>
                                      <small>{track.artist}</small>
                                      <small className="recap-last-played">{lastPlayedLabel}</small>
                                    </span>
                                  </button>
                                );
                              })}
                              {rediscoveryTracks.length > 12 ? (
                                <p className="recap-more">
                                  {t("{count} more songs are included in your playlist.").replace(
                                    "{count}",
                                    String(rediscoveryTracks.length - 12),
                                  )}
                                </p>
                              ) : null}
                            </div>
                          ) : null}
                        </section>
                      </>
                    ) : (
                      listeningError ? (
                        <div className="recap-loading" role="status">{t("Your recap is unavailable right now.")}</div>
                      ) : (
                        <AppLoadingSkeleton view="recap" compact listMode={listMode} label={t("Loading your listening history…")} />
                      )
                    )}
                  </div>
                ) : view === "playlists" ? (
              filteredPlaylists.length ? (
                <div className={`pl-grid${listMode === "list" ? " list-mode" : ""}`}>
                  {filteredPlaylists.map((playlist) => {
                    const coverTracks = playlistCoverTracks(playlist);
                    return (
                      <button
                        className="pl-card"
                        type="button"
                        key={playlist.id}
                        aria-label={`Open playlist ${playlist.name}`}
                        onClick={() => setView(`playlist:${playlist.id}`)}
                      >
                        <span className={`playlist-cover${coverTracks.length === 1 ? " single" : ""}${coverTracks.length ? "" : " is-empty"}`} aria-hidden="true">
                          {coverTracks.length
                            ? coverTracks.map((track) => <TrackImage key={track.id} track={track} thumbnail />)
                            : <Icon name="playlists" />}
                          <span className="playlist-cover-play"><Icon name="play" /></span>
                        </span>
                        <span className="pl-card-info">
                          <span className="pl-name">{playlist.name}</span>
                          <span className="pl-count">{playlist.trackIds.length} {t(playlist.trackIds.length === 1 ? "song" : "songs")}</span>
                        </span>
                        <span className="pl-card-arrow" aria-hidden="true"><Icon name="next" /></span>
                      </button>
                    );
                  })}
                </div>
              ) : (
                <div className="empty playlist-list-empty">
                  <div className="empty-orb"><Icon name={search.trim() ? "search" : "playlists"} /></div>
                  <h3>{search.trim() ? t("No playlists found") : t("Your playlists start here")}</h3>
                  <p>{search.trim() ? t("Try a different name or clear your search.") : t("Collect songs into playlists for every mood and moment.")}</p>
                  {search.trim()
                    ? <button className="btn" type="button" onClick={() => setSearch("")}>{t("Clear search")}</button>
                    : <button className="btn btn-primary" type="button" onClick={() => { setPlaylistName(""); setPlaylistNameError(false); setPlaylistModal({}); }}><Icon name="plus" /> {t("Create playlist")}</button>}
                </div>
              )
            ) : (
              <>
                {view === "library" && !search.trim() && playlistRecommendations.length > 0 ? (
                  <section className="playlist-recommendations" aria-labelledby="playlist-recommendations-title">
                    <div className="playlist-recommendations-heading">
                      <div>
                        <h2 id="playlist-recommendations-title">{t("Playlists to revisit")}</h2>
                        <p>{t("Playlists you haven't heard in 30 days, or haven't played yet.")}</p>
                      </div>
                    </div>
                    <div className="playlist-recommendations-list">
                      {playlistRecommendations.map(({ playlist, tracks: recommendationTracks }) => {
                        const coverTracks = playlistCoverTracks(playlist);
                        const lastPlayed = playlist.lastPlayedAt
                          ? t("Last played {date}").replace(
                              "{date}",
                              recapTrackDateFormatter.format(new Date(playlist.lastPlayedAt * 1000)),
                            )
                          : t("Not played yet");
                        const playLabel = t("Play playlist {name}").replace("{name}", playlist.name);
                        const trackCount = recommendationTracks.length;
                        const firstTrack = recommendationTracks[0];
                        return (
                          <article className="playlist-recommendation" key={playlist.id}>
                            <button
                              className="playlist-recommendation-open"
                              type="button"
                              aria-label={`${t("Open playlist")} ${playlist.name}`}
                              onClick={() => setView(`playlist:${playlist.id}`)}
                            >
                              <span className={`playlist-recommendation-cover playlist-cover${coverTracks.length === 1 ? " single" : ""}`}>
                                {coverTracks.map((track) => (
                                  <TrackImage key={track.id} track={track} thumbnail />
                                ))}
                              </span>
                              <span className="playlist-recommendation-copy">
                                <strong>{playlist.name}</strong>
                                <small>{trackCount} {t("songs")}</small>
                                <small className="playlist-recommendation-last-played">{lastPlayed}</small>
                              </span>
                            </button>
                            <button
                              className="playlist-recommendation-play"
                              type="button"
                              aria-label={playLabel}
                              disabled={!firstTrack}
                              onClick={() => {
                                if (firstTrack) {
                                  playFromList(recommendationTracks, firstTrack.id, playlist.id);
                                }
                              }}
                            >
                              <Icon name="play" />
                            </button>
                          </article>
                        );
                      })}
                    </div>
                  </section>
                ) : null}
                {playlistForView ? (
                  <div className="playlist-detail">
                    <button className="playlist-back" type="button" onClick={() => setView("playlists")}><Icon name="prev" /> {t("All playlists")}</button>
                    <section className="playlist-hero">
                      <div className={`playlist-hero-cover${playlistViewCovers.length === 1 ? " single" : ""}${playlistViewCovers.length ? "" : " is-empty"}`} aria-hidden="true">
                        {playlistViewCovers.length
                          ? playlistViewCovers.map((track) => <TrackImage key={track.id} track={track} thumbnail />)
                          : <Icon name="playlists" />}
                      </div>
                      <div className="playlist-hero-copy">
                        <span className="playlist-eyebrow">{t("PLAYLIST")}</span>
                        <h1>{playlistForView.name}</h1>
                        <p>{playlistForView.trackIds.length} {t(playlistForView.trackIds.length === 1 ? "song" : "songs")} {t("in this collection")}</p>
                        <div className="playlist-actions">
                          <button className="btn btn-primary" type="button" disabled={!visibleTracks.length} onClick={() => {
                            const firstTrack = visibleTracks[0];
                            if (firstTrack) playFromList(visibleTracks, firstTrack.id);
                          }}><Icon name="play" /> {t("Play")}</button>
                          <button className="btn" type="button" onClick={() => openPlaylistAdd(playlistForView.id)}><Icon name="plus" /> {t("Add songs")}</button>
                          <button className="btn" type="button" onClick={() => { setPlaylistName(playlistForView.name); setPlaylistNameError(false); setPlaylistModal({ playlist: playlistForView }); }}>{t("Rename")}</button>
                          <button className="btn btn-danger" type="button" onClick={() => {
                            const playlist = playlistForView;
                            removals.stage(`playlist:${playlist.id}`, playlist.name, async () => {
                              setPlaylists(usePlayerStore.getState().playlists.filter((item) => item.id !== playlist.id));
                              await saveMeta();
                            });
                            setView("playlists");
                          }}>{t("Delete")}</button>
                        </div>
                      </div>
                    </section>
                  </div>
                ) : null}
                {visibleTracks.length ? (
                  <>
                    {playlistForView ? (
                      <div className="playlist-track-heading">
                        <h2>{t("Songs")}</h2>
                        <span>{visibleTracks.length} {t(visibleTracks.length === 1 ? "song" : "songs")}</span>
                      </div>
                    ) : null}
                    {listMode === "grid" ? (
                      <div className="grid">{renderedTracks}</div>
                    ) : (
                      <div className="list">
                        <div className="list-head"><div /><div>{t("Title")}</div><div>{t("Album")}</div><div>{t("Time")}</div><div /></div>
                        {renderedTracks}
                      </div>
                    )}
                  </>
                ) : renderEmptyState()}
              </>
                )}
              </>
            )}
          </div>
        </div>
      </div>

      <div id="nowbar" className={`nowbar${currentTrack || isRemotePlayback ? "" : " hidden"}${isRemotePlayback ? " remote-playing" : ""}${lyricsOpen ? " lyrics-open" : ""}`} data-playback-status={isRemotePlayback ? connectState.playing ? "playing" : "paused" : playbackStatus} role="region" aria-label={t("Now playing")} aria-hidden={!(currentTrack || isRemotePlayback) || lyricsOpen || expandedPlayerOpen} inert={!(currentTrack || isRemotePlayback) || lyricsOpen || expandedPlayerOpen}
        onClick={(event) => {
          if (event.target instanceof Element && event.target.closest("button, .seek, input")) return;
          if (window.matchMedia("(max-width: 900px)").matches) {
            setExpandedPlayerOpen(true);
          }
        }}
      >
        <div className="now-track">
          <span className="now-art-wrap"><span className="now-art">{playerTrack ? <TrackImage track={playerTrack} /> : <img src={FALLBACK_ART} alt="" />}</span></span>
          <span className="now-meta">
            <button
              className="now-track-open"
              type="button"
              aria-label={playerTrack ? `Open player for ${playerTrack.title}` : t("Now playing")}
              onClick={(event) => {
                if (window.matchMedia("(max-width: 900px)").matches) {
                  openExpandedPlayer(event.currentTarget);
                }
              }}
            >
              <span className="now-title">{playerTrack?.title ?? (isRemotePlayback ? t("Playing on another device") : t("Not playing"))}</span>
            </button>
            <span className="now-artist">
              {playerTrack
                ? artistNames(playerTrack).map((name, index) => (
                    <Fragment key={name}>
                      {index > 0 ? <span className="artist-sep">, </span> : null}
                      <button className="artist-link" type="button" onClick={() => openArtist(name)}>
                        {name}
                      </button>
                    </Fragment>
                  ))
                : isRemotePlayback ? t("Playing on another device") : t("Not playing")}
            </span>
            {isRemotePlayback ? <span className="now-remote-status">{remotePlaybackLabel}</span> : null}
          </span>
          {playerTrack ? <button className={`now-fav${playerTrack.favorite ? " on" : ""}`} type="button" aria-label={t(playerTrack.favorite ? "Remove favorite" : "Favorite")} aria-pressed={playerTrack.favorite} onClick={() => toggleFavoriteFor(playerTrack)}><Icon name="heart" /></button> : null}
        </div>
        <div className="transport">
          <div className={`transport-btns${isRemotePlayback ? " remote-controls" : ""}`}>
            <button className={`tbtn${playerShuffle ? " on" : ""}`} type="button" title={t("Shuffle")} aria-label={t("Shuffle")} aria-pressed={playerShuffle} onClick={togglePlayerShuffle}><Icon name="shuffle" /></button>
            <button className="tbtn" type="button" title={t("Previous track")} aria-label={t("Previous track")} onClick={() => isRemotePlayback && connectState.ownerDeviceId ? sendActiveConnectCommand("previous", connectState.ownerDeviceId) : playPrevious()}><Icon name="prev" /></button>
            <button
              className="tbtn tbtn-play"
              type="button"
              title={!isRemotePlayback && playbackStatus === "failed" ? t("Playback failed. Press play to retry.") : t("Play or pause")}
              aria-label={t(playerIsPlaying ? "Pause" : "Play")}
              aria-busy={!isRemotePlayback && playbackStatus === "buffering"}
              onClick={() => isRemotePlayback && connectState.ownerDeviceId ? sendActiveConnectCommand(playerIsPlaying ? "pause" : "play", connectState.ownerDeviceId) : togglePlayback()}
            ><Icon name={playerIsPlaying ? "pause" : "play"} /></button>
            <button className="tbtn" type="button" title={t("Next track")} aria-label={t("Next track")} onClick={() => isRemotePlayback && connectState.ownerDeviceId ? sendActiveConnectCommand("next", connectState.ownerDeviceId) : playNext(false)}><Icon name="next" /></button>
            <button className={`tbtn${playerRepeat !== "off" ? " on" : ""}`} type="button" title={t(`Repeat: ${playerRepeat}`)} aria-label={t(`Repeat: ${playerRepeat}`)} aria-pressed={playerRepeat !== "off"} onClick={() => {
              if (!isRemotePlayback || !connectState.ownerDeviceId) { toggleRepeat(); return; }
              const next = playerRepeat === "off" ? "all" : playerRepeat === "all" ? "one" : "off";
              sendActiveConnectCommand("repeat", connectState.ownerDeviceId, undefined, next);
            }}><Icon name="repeat" />{playerRepeat === "one" ? <small>1</small> : null}</button>
          </div>
          <PlaybackSeek
            audioElement={audioElement}
            trackId={playerTrack?.id}
            duration={isRemotePlayback ? playerDuration : duration}
            onSeek={isRemotePlayback
              ? (time) => {
                  if (connectState.ownerDeviceId) sendActiveConnectCommand("seek", connectState.ownerDeviceId, time);
                }
              : seekTo}
            onResume={togglePlayback}
            variant="player"
            {...(isRemotePlayback ? { currentTime: playerPosition, isPlaying: playerIsPlaying } : {})}
          />
        </div>
        <div className="now-extra">
          {currentTrack?.coverSource === "musicbrainz" ? (
            <button
              ref={coverInfoButtonRef}
              className={`icon-btn player-control-cover-info${coverInfoOpen ? " on" : ""}`}
              type="button"
              title={t("Cover art info")}
              aria-label={t("Cover art info")}
              aria-haspopup="dialog"
              aria-expanded={coverInfoOpen}
              aria-controls="cover-art-info"
              onClick={(event) => {
                coverInfoReturnFocusRef.current = event.currentTarget;
                setCoverInfoTrackId(coverInfoOpen ? null : currentTrack?.id ?? null);
              }}
            >
              <Icon name="info" />
            </button>
          ) : null}
          <button className={`icon-btn player-control-lyrics${lyricsOpen ? " on" : ""}`} type="button" title={t("Lyrics (L)")} aria-label={t("Lyrics")} aria-pressed={lyricsOpen} onClick={() => setLyricsOpen(true)}><Icon name="lyrics" /></button>
          <button className={`icon-btn player-control-visualizer${visualizerOpen ? " on" : ""}`} type="button" title={t("Visualizer (V)")} aria-label={t("Visualizer")} aria-pressed={visualizerOpen} onClick={() => setVisualizerOpen(true)}><Icon name="visualizer" /></button>
          <button className={`icon-btn player-control-queue${queueOpen ? " on" : ""}`} type="button" title={t("Queue")} aria-label={t("Queue")} aria-pressed={queueOpen} onClick={() => setQueueOpen(!queueOpen)}><Icon name="queue" /></button>
          <div className="sleep-timer-control" ref={sleepTimerControlRef}>
            <button
              className={`icon-btn player-control-sleep-timer${sleepTimerEndsAt || sleepTimerEndTrackId ? " on" : ""}`}
              type="button"
              title={t("Sleep timer")}
              aria-label={t("Sleep timer")}
              aria-haspopup="dialog"
              aria-expanded={sleepTimerOpen}
              aria-controls="sleep-timer-options"
              aria-pressed={Boolean(sleepTimerEndsAt || sleepTimerEndTrackId)}
              disabled={!currentTrack}
              onClick={() => setSleepTimerOpen((open) => !open)}
            >
              <Icon name="timer" />
            </button>
            {sleepTimerOpen
              ? createPortal(
                  <div
                    className={expandedPlayerOpen ? "sleep-timer-overlay open player-sheet" : ""}
                    onClick={(event) => {
                      if (event.target === event.currentTarget) setSleepTimerOpen(false);
                    }}
                  >
                    <section
                      id="sleep-timer-options"
                      ref={sleepTimerPopoverRef}
                      className={expandedPlayerOpen ? "sleep-timer-card" : "sleep-timer-popover"}
                      role="dialog"
                      aria-modal={expandedPlayerOpen || undefined}
                      aria-label={t("Sleep timer")}
                      onClick={(event) => event.stopPropagation()}
                    >
                      <div className="sleep-timer-heading sheet-drag-handle" {...timerSwipe}>
                        <h3>{t("Sleep timer")}</h3>
                        <button
                          className="icon-btn"
                          type="button"
                          aria-label={t("Close")}
                          onClick={() => setSleepTimerOpen(false)}
                        >
                          <Icon name="close" />
                        </button>
                      </div>
                      <p className="sleep-timer-status" aria-live="polite">
                        {sleepTimerEndTrackId
                          ? t("At end of track")
                          : sleepTimerEndsAt
                            ? `${t("Time remaining")}: ${formatTime(sleepTimerRemaining)}`
                            : t("No timer set")}
                      </p>
                      <div className="sleep-timer-options">
                        {[5, 10, 15, 30, 45, 60].map((minutes) => (
                          <button
                            type="button"
                            className="sleep-timer-option"
                            key={minutes}
                            onClick={() => {
                              setSleepTimerRemaining(minutes * 60);
                              setSleepTimer(Date.now() + minutes * 60_000, null);
                              setSleepTimerOpen(false);
                            }}
                          >
                            {t(`${minutes} minutes`)}
                          </button>
                        ))}
                        <button
                          type="button"
                          className="sleep-timer-option"
                          onClick={() => {
                            if (currentTrack) setSleepTimer(null, currentTrack.id);
                            setSleepTimerOpen(false);
                          }}
                        >
                          {t("At end of track")}
                        </button>
                      </div>
                      {sleepTimerEndsAt || sleepTimerEndTrackId ? (
                        <button
                          className="sleep-timer-cancel"
                          type="button"
                          onClick={() => {
                            setSleepTimer(null, null);
                            setSleepTimerOpen(false);
                          }}
                        >
                          {t("Turn off timer")}
                        </button>
                      ) : null}
                    </section>
                  </div>,
                  document.querySelector("dialog:modal") ?? document.body,
                )
              : null}
          </div>
          {sleepTimerEndsAt || sleepTimerEndTrackId ? (
            <button
              className="sleep-timer-dock"
              type="button"
              title={t("Sleep timer")}
              aria-label={sleepTimerEndTrackId
                ? t("Sleep timer: at end of track")
                : `${t("Sleep timer")}: ${formatTime(sleepTimerRemaining)}`}
              onClick={() => setSleepTimerOpen(true)}
            >
              <Icon name="timer" />
              <span>{sleepTimerEndTrackId ? t("End of track") : formatTime(sleepTimerRemaining)}</span>
            </button>
          ) : null}
          <button
            className={`icon-btn player-control-offline${currentTrack?.offlineUrl ? " on" : ""}`}
            type="button"
            title={t(currentTrack?.offlineUrl ? "Remove offline download" : "Download for offline listening")}
            aria-label={t(currentTrack?.offlineUrl ? "Remove offline download" : "Download for offline listening")}
            aria-pressed={Boolean(currentTrack?.offlineUrl)}
            aria-busy={offlinePendingId === currentTrack?.id}
            disabled={!currentTrack || offlinePendingId !== null}
            onClick={() => {
              if (currentTrack) void toggleOfflineDownload(currentTrack);
            }}
          >
            <Icon name="offline" />
          </button>
          <button className={`icon-btn player-control-mute${muted ? " on" : ""}`} type="button" title={t(muted ? "Unmute" : "Mute")} aria-label={t(muted ? "Unmute" : "Mute")} aria-pressed={muted} onClick={() => {
          const audio = usePlayerStore.getState().audioElement;
          if (!audio) return;
          const nextMuted = !muted;
          setMuted(nextMuted);
          audio.muted = nextMuted;
          }}><Icon name={muted || volume === 0 ? "volume-muted" : "volume"} /></button>
          <div className="vol-wrap"><div className="vol-track" role="slider" tabIndex={0} aria-label={t("Volume")} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round((muted ? 0 : volume) * 100)} aria-valuetext={`${Math.round((muted ? 0 : volume) * 100)}%`} onClick={updateVolume} onKeyDown={(event) => {
            if (event.key !== "ArrowRight" && event.key !== "ArrowUp" && event.key !== "ArrowLeft" && event.key !== "ArrowDown") return;
            event.preventDefault();
            const direction = event.key === "ArrowRight" || event.key === "ArrowUp" ? 1 : -1;
            setVolume((current) => Math.max(0, Math.min(1, current + direction * 0.05)));
            setMuted(false);
          }}><div className="vol-fill" style={{ width: `${(muted ? 0 : volume) * 100}%` }} /></div></div>
        </div>
      </div>

      {coverInfoOpen && currentTrack?.coverSource === "musicbrainz" ? (
        createPortal(
          <section
            id="cover-art-info"
            ref={coverInfoPopoverRef}
            className="cover-info-popover"
            role="dialog"
            tabIndex={-1}
            aria-label={t("Cover art information")}
            onClick={(event) => event.stopPropagation()}
          >
          <div className="cover-info-heading">
            <span className="cover-info-icon"><Icon name="info" /></span>
            <div>
              <p>{t("NOW PLAYING")}</p>
              <h2>{t("Cover art source")}</h2>
            </div>
            <button
              className="icon-btn"
              type="button"
              aria-label={t("Close cover art information")}
              onClick={() => {
                setCoverInfoTrackId(null);
                const returnFocusTarget = coverInfoReturnFocusRef.current ?? coverInfoButtonRef.current;
                returnFocusTarget?.focus();
                coverInfoReturnFocusRef.current = null;
              }}
            >
              <Icon name="close" />
            </button>
          </div>
          <p className="cover-info-copy">
            {t("This cover is provided through MusicBrainz and the Cover Art Archive.")}
          </p>
          <p className="cover-info-note">
            {t("Vervfy links to the image instead of storing a copy.")}
          </p>
          <div className="cover-info-links">
            <a href="https://musicbrainz.org/" target="_blank" rel="noopener noreferrer">
              MusicBrainz <span aria-hidden="true">↗</span>
            </a>
            <a href="https://coverartarchive.org/" target="_blank" rel="noopener noreferrer">
              Cover Art Archive <span aria-hidden="true">↗</span>
            </a>
            <Link href="/credits">{t("View all credits")} <span aria-hidden="true">→</span></Link>
          </div>
          </section>,
          document.querySelector("dialog:modal") ?? document.body,
        )
      ) : null}

      {expandedPlayer}
      {trackMenu && trackMenuTrack ? (
        <TrackMenuPortal
          onClose={() => setTrackMenu(null)}
          track={trackMenuTrack}
          anchor={trackMenu.anchor}
          view={view}
          playlists={playlists}
          offlinePendingId={offlinePendingId}
          expandedPlayerOpen={expandedPlayerOpen}
          onPlayNext={() => {
            addToQueue(trackMenuTrack, true);
            setTrackMenu(null);
          }}
          onAddToQueue={() => {
            addToQueue(trackMenuTrack);
            setTrackMenu(null);
          }}
          onAddToPlaylist={() => {
            setExpandedPlayerOpen(false);
            setPlaylistPicker(trackMenuTrack.id);
            setTrackMenu(null);
          }}
          onToggleOffline={() => void toggleOfflineDownload(trackMenuTrack)}
          onToggleFavorite={() => {
            toggleFavoriteFor(trackMenuTrack);
            setTrackMenu(null);
          }}
          onViewArtist={openArtist}
          onOpenSleepTimer={() => {
            setTrackMenu(null);
            setSleepTimerOpen(true);
          }}
          onShare={() => {
            setTrackMenu(null);
            void shareTrack(trackMenuTrack);
          }}
          onRemoveFromPlaylist={
            view.startsWith("playlist:")
              ? () => removeTrackFromPlaylist(view.slice("playlist:".length), trackMenuTrack)
              : undefined
          }
          onAddOrChangeCover={() => openCoverEditor(trackMenuTrack)}
          onRetryCover={() => void retryCoverLookup(trackMenuTrack)}
          onCoverInfo={() => {
            coverInfoReturnFocusRef.current = mobilePlayerMenuButtonRef.current;
            setCoverInfoTrackId(trackMenuTrack.id);
            setTrackMenu(null);
          }}
          onEditDetails={() => openMetadataEditor(trackMenuTrack)}
          onRemove={() => {
            setExpandedPlayerOpen(false);
            void removeTrack(trackMenuTrack);
          }}
        />
      ) : null}
      {lyricsOpen && playerTrack ? (
        <LyricsOverlay
          key={playerTrack.id}
          track={playerTrack}
          currentTime={playerPosition}
          duration={playerDuration}
          isPlaying={playerIsPlaying}
          remotePlayback={isRemotePlayback}
          onSeek={isRemotePlayback
            ? (time) => {
                if (connectState.ownerDeviceId) sendActiveConnectCommand("seek", connectState.ownerDeviceId, time);
              }
            : seekTo}
          onClose={() => setLyricsOpen(false)}
          onOpenArtist={openArtist}
          onToast={notify}
          onPrevious={() => isRemotePlayback && connectState.ownerDeviceId
            ? sendActiveConnectCommand("previous", connectState.ownerDeviceId)
            : playPrevious()}
          onNext={() => isRemotePlayback && connectState.ownerDeviceId
            ? sendActiveConnectCommand("next", connectState.ownerDeviceId)
            : playNext(false)}
          onTogglePlayback={() => isRemotePlayback && connectState.ownerDeviceId
            ? sendActiveConnectCommand(playerIsPlaying ? "pause" : "play", connectState.ownerDeviceId)
            : togglePlayback()}
          onToggleShuffle={togglePlayerShuffle}
          onToggleRepeat={() => {
            if (!isRemotePlayback || !connectState.ownerDeviceId) {
              toggleRepeat();
              return;
            }
            const next = playerRepeat === "off" ? "all" : playerRepeat === "all" ? "one" : "off";
            sendActiveConnectCommand("repeat", connectState.ownerDeviceId, undefined, next);
          }}
          shuffle={playerShuffle}
          repeat={playerRepeat}
        />
      ) : null}
      {visualizerOpen ? <VisualizerOverlay onClose={() => setVisualizerOpen(false)} /> : null}
      {yearlyRecapOpen && listeningSummary && typeof document !== "undefined"
        ? createPortal(
            <dialog
              ref={yearlyRecapDialogRef}
              className="yearly-recap-dialog"
              aria-labelledby="yearly-recap-title"
              onClose={() => setYearlyRecapOpen(false)}
              onClick={(event) => {
                if (event.target !== event.currentTarget) return;
                const bounds = event.currentTarget.getBoundingClientRect();
                if (
                  event.clientX < bounds.left ||
                  event.clientX > bounds.right ||
                  event.clientY < bounds.top ||
                  event.clientY > bounds.bottom
                ) {
                  yearlyRecapDialogRef.current?.close();
                }
              }}
            >
              <header className="yearly-recap-header">
                <div>
                  <span className="recap-period-label">{t("Yearly recap")}</span>
                  <h2 id="yearly-recap-title">{listeningSummary.yearLabel}</h2>
                </div>
                <button
                  className="icon-btn"
                  type="button"
                  aria-label={t("Close")}
                  onClick={() => yearlyRecapDialogRef.current?.close()}
                >
                  <Icon name="close" />
                </button>
              </header>
              <ListeningRecapCard
                title={listeningSummary.yearLabel}
                period={t("Yearly recap")}
                summary={listeningSummary.year}
                tracksById={tracksById}
                onPlay={(track) => playFromList(tracks, track.id)}
                showHeading={false}
              />
            </dialog>,
            document.body,
          )
        : null}
      {shortcutsOpen ? <Modal open={true} onDismiss={() => setShortcutsOpen(false)} className="queue-picker-overlay open" role="dialog" aria-modal="true" aria-label={t("Keyboard shortcuts")} onClick={() => setShortcutsOpen(false)}>
        <section className="queue-picker-card shortcuts-dialog" onClick={(event) => event.stopPropagation()}>
          <div className="queue-picker-head sheet-drag-handle" {...shortcutsSwipe}><h3>{t("Keyboard shortcuts")}</h3><button className="icon-btn" type="button" aria-label={t("Close shortcuts")} onClick={() => setShortcutsOpen(false)}><Icon name="close" /></button></div>
          <div className="queue-picker-list"><p><kbd>{t("Space")}</kbd><span>{t("Play / pause")}</span></p><p><kbd>Shift + ← / →</kbd><span>{t("Previous / next track")}</span></p><p><kbd>← / →</kbd><span>{t("Seek 5 seconds")}</span></p><p><kbd>↑ / ↓</kbd><span>{t("Volume")}</span></p><p><kbd>M</kbd><span>{t("Mute")}</span></p><p><kbd>F</kbd><span>{t("Favorite current track")}</span></p><p><kbd>L</kbd><span>{t("Lyrics")}</span></p><p><kbd>V</kbd><span>{t("Visualizer")}</span></p><p><kbd>⌘ / Ctrl K</kbd><span>{t("Command menu")}</span></p><p><kbd>/</kbd><span>{t("Search")}</span></p><p><kbd>?</kbd><span>{t("Shortcuts")}</span></p><p><kbd>Esc</kbd><span>{t("Close panels")}</span></p></div>
        </section>
      </Modal> : null}

      <aside ref={queuePanelRef} className={`side-panel${queueOpen ? " open" : ""}`} aria-label={t("Up next")}>
        <div className="side-head sheet-drag-handle" {...queueSwipe}><h3>{t("Up next")}</h3><div className="side-head-actions"><button className="icon-btn" type="button" title={t("Add from library")} onClick={() => setQueuePickerOpen(true)}><Icon name="plus" /></button><button className="icon-btn" type="button" title={t("Close queue")} onClick={() => setQueueOpen(false)}><Icon name="close" /></button></div></div>
        <div className="side-body">
          {queue.length === 0 ? <div className="side-empty"><p>{t("Your queue is empty.")}</p><button className="btn" type="button" onClick={() => setQueuePickerOpen(true)}>{t("Add from library")}</button></div> : queue.map((trackId, index) => {
            const track = tracks.find((item) => item.id === trackId);
            if (!track) return null;
            return <div
              className={`q-row${index === queueIndex ? " playing" : ""}${queueDragIndex === index ? " dragging" : ""}${queueDragOverIndex === index ? " drag-over" : ""}`}
              key={`${trackId}-${queue.slice(0, index).filter((id) => id === trackId).length}`}
              data-queue-index={index}
            ><button
              className="q-drag"
              type="button"
              title={`Drag to reorder ${track.title}`}
              aria-label={`Drag to reorder ${track.title}`}
              onPointerDown={(event) => {
                if (!event.isPrimary || event.button !== 0) return;
                event.preventDefault();
                queuePointerDragRef.current = { pointerId: event.pointerId, fromIndex: index };
                event.currentTarget.setPointerCapture(event.pointerId);
                setQueueDragIndex(index);
              }}
              onPointerMove={(event) => {
                const drag = queuePointerDragRef.current;
                if (!drag || drag.pointerId !== event.pointerId) return;
                const row = document.elementFromPoint(event.clientX, event.clientY)
                  ?.closest<HTMLElement>(".q-row[data-queue-index]");
                const overIndex = row ? Number(row.dataset.queueIndex) : null;
                setQueueDragOverIndex(overIndex !== null && Number.isInteger(overIndex) ? overIndex : null);
              }}
              onPointerUp={(event) => {
                const drag = queuePointerDragRef.current;
                if (!drag || drag.pointerId !== event.pointerId) return;
                const row = document.elementFromPoint(event.clientX, event.clientY)
                  ?.closest<HTMLElement>(".q-row[data-queue-index]");
                const targetIndex = row ? Number(row.dataset.queueIndex) : null;
                queuePointerDragRef.current = null;
                setQueueDragIndex(null);
                setQueueDragOverIndex(null);
                if (targetIndex !== null && Number.isInteger(targetIndex)) {
                  reorderQueue(drag.fromIndex, targetIndex);
                }
              }}
              onPointerCancel={(event) => {
                if (queuePointerDragRef.current?.pointerId !== event.pointerId) return;
                queuePointerDragRef.current = null;
                setQueueDragIndex(null);
                setQueueDragOverIndex(null);
              }}
            ><Icon name="drag" /></button><span className="q-reorder">
              <button type="button" className="icon-btn" aria-disabled={index === 0} aria-label={`${t("Move up")}: ${track.title}`} onClick={() => { if (index === 0) return; reorderQueue(index, index - 1); notify(t("Queue position {position} of {total}").replace("{position}", String(index)).replace("{total}", String(queue.length))); }}>↑</button>
              <button type="button" className="icon-btn" aria-disabled={index === queue.length - 1} aria-label={`${t("Move down")}: ${track.title}`} onClick={() => { if (index === queue.length - 1) return; reorderQueue(index, index + 1); notify(t("Queue position {position} of {total}").replace("{position}", String(index + 2)).replace("{total}", String(queue.length))); }}>↓</button>
              </span><TrackImage track={track} thumbnail /><button className="q-meta" type="button" onClick={() => playQueueIndex(index)}><span className="q-title">{track.title}</span><span className="q-artist">{track.artist}</span></button><button className="icon-btn q-remove" type="button" title={t("Remove from queue")} aria-label={`${t("Remove from queue")}: ${track.title}`} onClick={() => removeFromQueue(index)}><Icon name="close" /></button></div>;
          })}
        </div>
      </aside>

      <Modal open={queuePickerOpen} onDismiss={() => setQueuePickerOpen(false)} className={`queue-picker-overlay${queuePickerOpen ? " open" : ""}`} role="dialog" aria-modal="true" aria-label={t("Add from library")}>
        <div className="queue-picker-card">
          <div className="queue-picker-head sheet-drag-handle" {...queuePickerSwipe}><h3>{t("Add from library")}</h3><button className="icon-btn" type="button" title={t("Close")} onClick={() => setQueuePickerOpen(false)}><Icon name="close" /></button></div>
          <label className="queue-picker-search"><Icon name="search" /><input value={queueSearch} onChange={(event) => setQueueSearch(event.target.value)} placeholder={t("Search library")} aria-label={t("Search library")} /></label>
          <div className="queue-picker-list">{filteredQueueTracks.length ? filteredQueueTracks.map((track) => <button className="qp-row" type="button" key={track.id} onClick={(event) => {
            event.stopPropagation();
            addToQueue(track);
            setQueuePickerOpen(true);
          }}><TrackImage track={track} thumbnail /><span className="qp-meta"><span className="qp-title">{track.title}</span><span className="qp-artist">{track.artist}</span></span><span className="qp-add"><Icon name="plus" /></span></button>) : <div className="queue-picker-empty">{tracks.length ? t("No tracks match your search.") : t("Your library is empty")}</div>}</div>
        </div>
      </Modal>

      <Modal open={Boolean(playlistModal)} onDismiss={() => setPlaylistModal(null)} className={`queue-picker-overlay playlist-name-overlay${playlistModal ? " open" : ""}`} role="dialog" aria-modal="true" aria-labelledby="playlistNameTitle">
        <form className="queue-picker-card playlist-name-card" onSubmit={createOrRenamePlaylist}>
          <div className="queue-picker-head"><h3 id="playlistNameTitle">{playlistModal?.playlist ? t("Rename playlist") : t("New playlist")}</h3><button className="icon-btn" type="button" title={t("Close")} onClick={() => setPlaylistModal(null)}><Icon name="close" /></button></div>
          <label className="playlist-name-label" htmlFor="playlistNameInput">{t("Playlist name")}</label>
          <input ref={playlistNameInputRef} className="playlist-name-input" id="playlistNameInput" maxLength={200} value={playlistName} aria-invalid={playlistNameError || undefined} aria-describedby={playlistNameError ? "playlistNameError" : undefined} onChange={(event) => { setPlaylistName(event.target.value); if (event.target.value.trim()) setPlaylistNameError(false); }} />
          {playlistNameError ? <p className="playlist-name-error" id="playlistNameError" role="alert">{t("Enter a playlist name.")}</p> : null}
          <div className="playlist-name-actions"><button className="btn" type="button" onClick={() => setPlaylistModal(null)}>{t("Cancel")}</button><button className="btn btn-primary" type="submit">{playlistModal?.playlist ? t("Save") : t("Create")}</button></div>
        </form>
      </Modal>

      <Modal open={Boolean(playlistPicker)} onDismiss={() => setPlaylistPicker(null)} className={`queue-picker-overlay${playlistPicker ? " open" : ""}`} role="dialog" aria-modal="true" aria-label={t("Add track to playlist")}>
        <div className="queue-picker-card">
          <div className="queue-picker-head sheet-drag-handle" {...playlistPickerSwipe}><h3>{t("Add to playlist")}</h3><button className="icon-btn" type="button" title={t("Close")} onClick={() => setPlaylistPicker(null)}><Icon name="close" /></button></div>
          <div className="queue-picker-list">{playlists.length ? playlists.map((playlist) => {
            const trackId = playlistPicker;
            const inPlaylist = trackId ? playlist.trackIds.includes(trackId) : false;
            return <button className={`qp-row${inPlaylist ? " in-playlist" : ""}`} type="button" key={playlist.id} disabled={inPlaylist} onClick={() => {
              if (trackId) addTrackToPlaylist(playlist.id, trackId);
              setPlaylistPicker(null);
              notify(t("Added to “{name}”.").replace("{name}", playlist.name));
            }}><span className="qp-meta"><span className="qp-title">{playlist.name}</span><span className="qp-artist">{playlist.trackIds.length} {t("tracks")}</span></span><span className="qp-add">{inPlaylist ? "✓" : <Icon name="plus" />}</span></button>;
          }) : <div className="queue-picker-empty">{t("Create a playlist first.")}</div>}</div>
          <div className="playlist-name-actions"><button className="btn btn-primary" type="button" onClick={() => { setPlaylistPicker(null); setPlaylistName(""); setPlaylistNameError(false); setPlaylistModal({ trackId: playlistPicker ?? undefined }); }}>{t("New playlist")}</button></div>
        </div>
      </Modal>

      <Modal open={Boolean(playlistAddTarget)} onDismiss={() => setPlaylistAddTarget(null)} className={`queue-picker-overlay${playlistAddTarget ? " open" : ""}`} role="dialog" aria-modal="true" aria-label={t("Add tracks to playlist")}>
        <div className="queue-picker-card">
          <div className="queue-picker-head sheet-drag-handle" {...playlistAddSwipe}><h3>{t("Add from library")}</h3><button className="icon-btn" type="button" title={t("Close")} onClick={() => setPlaylistAddTarget(null)}><Icon name="close" /></button></div>
          <label className="queue-picker-search">
            <Icon name="search" />
            <input
              type="search"
              value={playlistAddSearch}
              onChange={(event) => setPlaylistAddSearch(event.target.value)}
              placeholder={t("Search songs, artists, or albums")}
              aria-label={t("Search songs, artists, or albums")}
            />
          </label>
          <div className="queue-picker-list">
            {filteredTracksAvailableToAdd.length ? filteredTracksAvailableToAdd.map((track) => <button className="qp-row" type="button" key={track.id} onClick={() => {
              if (playlistAddTarget) addTrackToPlaylist(playlistAddTarget, track.id);
              notify(t("Added “{name}” to the playlist.").replace("{name}", track.title));
            }}><TrackImage track={track} thumbnail /><span className="qp-meta"><span className="qp-title">{track.title}</span><span className="qp-artist">{track.artist}</span></span><span className="qp-add"><Icon name="plus" /></span></button>) : <div className="queue-picker-empty">{tracksAvailableToAdd.length ? t("No tracks match your search.") : tracks.length ? t("Every song in your library is already in this playlist.") : t("Your library is empty.")}</div>}
          </div>
        </div>
      </Modal>

      {coverEditorTrack ? (
        <Modal open={true} onDismiss={() => { if (!coverPending) closeCoverEditor(); }}
          className="queue-picker-overlay open"
          role="dialog"
          aria-modal="true"
          aria-labelledby="coverEditorTitle"
          onClick={(event) => {
            if (event.target === event.currentTarget && !coverPending) closeCoverEditor();
          }}
        >
          <section className="queue-picker-card track-editor-card">
            <div className="queue-picker-head">
              <h3 id="coverEditorTitle">{t("Cover for")} {coverEditorTrack.title}</h3>
              <button className="icon-btn" type="button" aria-label={t("Close")} onClick={closeCoverEditor} disabled={coverPending}>
                <Icon name="close" />
              </button>
            </div>
            <img
              className="track-cover-preview"
              src={coverPreview ?? coverEditorTrack.coverUrl}
              alt={`${t("Current cover for")} ${coverEditorTrack.title}`}
            />
            <p className="track-editor-help">{t("JPEG, PNG, or WebP; up to 5 MB.")}</p>
            <label className="track-editor-check">
              <input
                type="checkbox"
                checked={applyCoverToAlbum}
                disabled={!coverEditorTrack.album.trim() || /^unknown album$/i.test(coverEditorTrack.album.trim()) || coverPending}
                onChange={(event) => {
                  setApplyCoverToAlbum(event.currentTarget.checked);
                  if (!event.currentTarget.checked) setReplaceAlbumUserCovers(false);
                }}
              />
              <span>{t("Apply to all tracks of this album")}</span>
            </label>
            {!coverEditorTrack.album.trim() || /^unknown album$/i.test(coverEditorTrack.album.trim()) ? (
              <p className="track-editor-help">{t("An album name is required to apply a cover to the album.")}</p>
            ) : null}
            {applyCoverToAlbum ? (
              <label className="track-editor-check track-editor-check-warning">
                <input
                  type="checkbox"
                  checked={replaceAlbumUserCovers}
                  disabled={coverPending}
                  onChange={(event) => setReplaceAlbumUserCovers(event.currentTarget.checked)}
                />
                <span>{t("Also replace covers you uploaded on this album")}</span>
              </label>
            ) : null}
            <input
              ref={coverFileInputRef}
              className="hidden-input"
              type="file"
              accept="image/jpeg,image/png,image/webp"
              onChange={(event) => {
                const selected = event.currentTarget.files?.[0] ?? null;
                event.currentTarget.value = "";
                if (!selected) return;
                if (selected.size > 5 * 1024 * 1024) {
                  setCoverError(t("Cover image must be 5 MB or smaller."));
                  return;
                }
                if (!["image/jpeg", "image/png", "image/webp"].includes(selected.type)) {
                  setCoverError(t("Choose a JPEG, PNG, or WebP image."));
                  return;
                }
                if (coverPreviewUrlRef.current) URL.revokeObjectURL(coverPreviewUrlRef.current);
                const previewUrl = URL.createObjectURL(selected);
                coverPreviewUrlRef.current = previewUrl;
                setCoverFile(selected);
                setCoverPreview(previewUrl);
                setCoverError("");
              }}
            />
            <div className="track-editor-error" role="alert">{coverError}</div>
            <div className="playlist-name-actions">
              <button className="btn" type="button" onClick={() => coverFileInputRef.current?.click()} disabled={coverPending}>
                {t("Choose cover image")}
              </button>
              {coverEditorTrack.coverSource === "user" ? (
                <button className="btn btn-danger" type="button" onClick={() => void removeCover()} disabled={coverPending}>
                  {coverPending ? t("Removing cover…") : t("Remove cover")}
                </button>
              ) : null}
              <button className="btn" type="button" onClick={() => void recoverEmbeddedCover()} disabled={coverPending}>
                {coverPending ? t("Recovering cover…") : t("Recover embedded cover")}
              </button>
              {coverEditorTrack.coverSource !== "upload" && coverEditorTrack.coverSource !== "user" ? (
                <button
                  className="btn"
                  type="button"
                  onClick={() => void retryCoverLookup(coverEditorTrack)}
                  disabled={coverPending}
                >
                  {t("Retry cover")}
                </button>
              ) : null}
              <button className="btn btn-primary" type="button" onClick={() => void saveCover()} disabled={coverPending || !coverFile}>
                {coverPending ? t("Saving cover…") : t("Save cover")}
              </button>
            </div>
          </section>
        </Modal>
      ) : null}

      {metadataEditorTrack ? (
        <Modal open={true} onDismiss={() => { if (!metadataPending) setMetadataEditorTrack(null); }}
          className="queue-picker-overlay open"
          role="dialog"
          aria-modal="true"
          aria-labelledby="trackDetailsTitle"
          onClick={(event) => {
            if (event.target === event.currentTarget && !metadataPending) setMetadataEditorTrack(null);
          }}
        >
          <form className="queue-picker-card track-editor-card" onSubmit={saveTrackDetails}>
            <div className="queue-picker-head">
              <h3 id="trackDetailsTitle">{t("Track details")}</h3>
              <button className="icon-btn" type="button" aria-label={t("Close")} onClick={() => setMetadataEditorTrack(null)} disabled={metadataPending}>
                <Icon name="close" />
              </button>
            </div>
            {(["title", "artist", "album"] as const).map((field) => (
              <label className="track-editor-field" key={field}>
                <span>{t(field === "title" ? "Title" : field === "artist" ? "Artist" : "Album")}</span>
                <input
                  maxLength={200}
                  required
                  value={metadataDraft[field]}
                  onChange={(event) => setMetadataDraft((current) => ({ ...current, [field]: event.target.value }))}
                />
              </label>
            ))}
            <div className="track-editor-error" role="alert">{metadataError}</div>
            <div className="playlist-name-actions">
              <button className="btn" type="button" onClick={() => setMetadataEditorTrack(null)} disabled={metadataPending}>{t("Cancel")}</button>
              <button className="btn btn-primary" type="submit" disabled={metadataPending}>
                {metadataPending ? t("Saving…") : t("Save changes")}
              </button>
            </div>
          </form>
        </Modal>
      ) : null}

      <input
        ref={fileInputRef}
        className="hidden-input"
        type="file"
        accept={AUDIO_FILE_ACCEPT}
        multiple
        onChange={(event) => {
          if (event.currentTarget.files) void uploadFiles(event.currentTarget.files);
          event.currentTarget.value = "";
        }}
      />
      <input
        ref={folderInputRef}
        className="hidden-input"
        type="file"
        accept={AUDIO_FILE_ACCEPT}
        multiple
        {...({ webkitdirectory: "", directory: "" } as Record<string, string>)}
        onChange={(event) => {
          if (event.currentTarget.files) void uploadFiles(event.currentTarget.files);
          event.currentTarget.value = "";
        }}
      />
      {isDraggingFiles ? <div className="drop-overlay show" role="status" aria-live="polite" onDragLeave={() => setIsDraggingFiles(false)} onDrop={(event) => {
        event.preventDefault();
        setIsDraggingFiles(false);
        void uploadFiles(event.dataTransfer.files);
      }}><h3>{t("Drop to add music")}</h3><p>{t("Your files are uploaded to your account.")}</p></div> : null}
      {uploadStatus && typeof document !== "undefined"
        ? createPortal(<div className="toasts" role="status" aria-live="polite" aria-atomic="true"><div className="toast">{uploadStatus}</div></div>, document.body)
        : null}
      {removals.items.length > 0 && typeof document !== "undefined" ? createPortal(
        <div className="undo-toasts" aria-label={t("Pending removals")}>
          {removals.items.map((item) => <div className="toast undo-toast" key={item.id} onPointerEnter={() => removals.pause(item.id)} onPointerLeave={() => removals.resume(item.id)} onFocus={() => removals.pause(item.id)} onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) removals.resume(item.id); }}>
            <span className="undo-toast-mark" aria-hidden="true">↶</span>
            <span className="undo-toast-copy" role="status"><strong>{item.label}</strong><small>{t(item.busy ? "Removing…" : "Removal pending")}</small></span>
            <button type="button" disabled={item.busy} onClick={() => removals.undo(item.id)}>{t("Undo")}</button>
          </div>)}
        </div>, document.body) : null}
      {toast && typeof document !== "undefined"
        ? createPortal(<div className="toasts" role="status" aria-live="polite" aria-atomic="true"><div className="toast">{t(toast)}</div></div>, document.body)
        : null}
    </div>
    </ArtworkAccountContext.Provider>
  );
}
