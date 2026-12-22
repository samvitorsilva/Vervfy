"use client";

import Modal from "@/components/modal";

import { Fragment } from "react";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { apiFetch, expectOk } from "@/lib/api/client";
import { artistNames } from "@/components/artist-explorer";
import ResilientImage from "@/components/resilient-image";
import type { CachedLyrics, RepeatMode, TrackRecord } from "@/store/player-store";
import { usePlayerStore } from "@/store/player-store";
import { useLanguage } from "@/lib/i18n";
import { getPlaybackController } from "@/lib/playback-controller";

interface TimedLine {
  time: number;
  text: string;
}

function syncSafeInteger(bytes: Uint8Array, offset: number): number {
  return (
    ((bytes[offset] & 0x7f) << 21) |
    ((bytes[offset + 1] & 0x7f) << 14) |
    ((bytes[offset + 2] & 0x7f) << 7) |
    (bytes[offset + 3] & 0x7f)
  );
}

function bigEndianInteger(bytes: Uint8Array, offset: number, length: number): number {
  let value = 0;
  for (let index = 0; index < length; index += 1) {
    value = value * 256 + bytes[offset + index];
  }
  return value;
}

function decodeId3Text(bytes: Uint8Array, encoding: number): string {
  try {
    const decoderName =
      encoding === 0 ? "latin1" : encoding === 1 ? "utf-16" : encoding === 2 ? "utf-16be" : "utf-8";
    return new TextDecoder(decoderName).decode(bytes).replace(/\0+$/g, "");
  } catch {
    return "";
  }
}

function findId3Terminator(bytes: Uint8Array, start: number, wide: boolean): number {
  const step = wide ? 2 : 1;
  for (let index = start; index < bytes.length - (wide ? 1 : 0); index += step) {
    if (bytes[index] === 0 && (!wide || bytes[index + 1] === 0)) return index;
  }
  return bytes.length;
}

function removeUnsynchronization(bytes: Uint8Array): Uint8Array {
  const output: number[] = [];
  for (let index = 0; index < bytes.length; index += 1) {
    output.push(bytes[index]);
    if (bytes[index] === 0xff && bytes[index + 1] === 0) index += 1;
  }
  return Uint8Array.from(output);
}

function parseSynchronizedId3Frame(frame: Uint8Array): TimedLine[] | null {
  try {
    const encoding = frame[0];
    const wide = encoding === 1 || encoding === 2;
    let index = 6;
    const descriptionEnd = findId3Terminator(frame, index, wide);
    index = descriptionEnd + (wide ? 2 : 1);
    const lines: TimedLine[] = [];
    while (index < frame.length) {
      const textEnd = findId3Terminator(frame, index, wide);
      if (textEnd >= frame.length) break;
      const text = decodeId3Text(frame.subarray(index, textEnd), encoding);
      index = textEnd + (wide ? 2 : 1);
      if (index + 4 > frame.length) break;
      const timestamp = bigEndianInteger(frame, index, 4);
      index += 4;
      if (Number.isFinite(timestamp)) {
        lines.push({ time: timestamp * (frame[4] === 1 ? 26.122 : 1), text });
      }
    }
    return lines.length ? lines.sort((left, right) => left.time - right.time) : null;
  } catch {
    return null;
  }
}

function parseUnsynchronizedId3Frame(frame: Uint8Array): string | null {
  try {
    const encoding = frame[0];
    const wide = encoding === 1 || encoding === 2;
    const descriptionEnd = findId3Terminator(frame, 4, wide);
    const text = decodeId3Text(frame.subarray(descriptionEnd + (wide ? 2 : 1)), encoding).trim();
    return text || null;
  } catch {
    return null;
  }
}

async function readEmbeddedLyrics(trackId: string, signal: AbortSignal): Promise<LyricsData | null> {
  const readRange = async (start: number, end: number): Promise<Uint8Array | null> => {
    const response = await apiFetch(`/api/tracks/${encodeURIComponent(trackId)}/stream`, {
      cache: "no-store",
      headers: { Range: `bytes=${start}-${end}` },
      signal,
    });
    if (response.status !== 206) return null;
    return new Uint8Array(await response.arrayBuffer());
  };

  let bytes = await readRange(0, 256 * 1024 - 1);
  if (!bytes) return null;
  if (bytes.length < 10 || bytes[0] !== 0x49 || bytes[1] !== 0x44 || bytes[2] !== 0x33) {
    return null;
  }

  const tagLength = 10 + syncSafeInteger(bytes, 6);
  if (tagLength > 32 * 1024 * 1024) return null;
  if (tagLength > bytes.length) {
    const remainder = await readRange(bytes.length, tagLength - 1);
    if (!remainder) return null;
    const completeTag = new Uint8Array(bytes.length + remainder.length);
    completeTag.set(bytes);
    completeTag.set(remainder, bytes.length);
    bytes = completeTag;
  }

  const version = bytes[3];
  const tagEnd = Math.min(bytes.length, 10 + syncSafeInteger(bytes, 6));
  let offset = 10;
  if (version === 2 && (bytes[5] & 0x40) !== 0) return null;
  if (version >= 3 && (bytes[5] & 0x40) !== 0) {
    const extendedSize = version === 3
      ? bigEndianInteger(bytes, offset, 4) + 4
      : syncSafeInteger(bytes, offset);
    offset += extendedSize;
  }
  const body = (bytes[5] & 0x80) !== 0
    ? removeUnsynchronization(bytes.subarray(offset, tagEnd))
    : bytes.subarray(offset, tagEnd);
  offset = 0;

  while (offset + (version === 2 ? 6 : 10) <= body.length) {
    const headerSize = version === 2 ? 6 : 10;
    const idLength = version === 2 ? 3 : 4;
    const frameId = String.fromCharCode(...body.subarray(offset, offset + idLength));
    if (!frameId.trim() || /^\0+$/.test(frameId)) break;
    const frameSize = version === 2
      ? bigEndianInteger(body, offset + 3, 3)
      : version === 4
        ? syncSafeInteger(body, offset + 4)
        : bigEndianInteger(body, offset + 4, 4);
    const frameFlags = version === 2 ? 0 : bigEndianInteger(body, offset + 8, 2);
    const start = offset + headerSize;
    const end = start + frameSize;
    if (!frameSize || end > body.length) break;
    offset = end;
    if (
      version !== 2 &&
      (version === 4 ? (frameFlags & 0x000c) !== 0 : (frameFlags & 0x00c0) !== 0)
    ) continue;

    let frame = body.subarray(start, end);
    if (version === 4 && (frameFlags & 0x0002) !== 0) frame = removeUnsynchronization(frame);
    if (["SYLT", "SLT"].includes(frameId)) {
      const lines = parseSynchronizedId3Frame(frame);
      if (lines) return { source: "sylt", lines };
    }
    if (["USLT", "ULT"].includes(frameId)) {
      const text = parseUnsynchronizedId3Frame(frame);
      if (text) return { source: "uslt", text };
    }
  }
  return null;
}

type LyricsData = CachedLyrics;
const LYRICS_FALLBACK_COVER =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 300'%3E%3Crect width='300' height='300' fill='%2312151e'/%3E%3C/svg%3E";

const LYRICS_CACHE_TTL_MS = 3 * 24 * 60 * 60 * 1000;
const LYRICS_CACHE_PREFIX = "vervfy:lrclib:v4:";
let lyricsProviderEnabledPromise: Promise<boolean> | null = null;
const LRCLIB_SYNC_CORRECTIONS_MS = new Map([
  ["the chainsmokers|don t let me down", 1800],
  ["tate mcrae|just keep watching", 1800],
]);

async function isLrclibEnabled(): Promise<boolean> {
  if (!lyricsProviderEnabledPromise) {
    lyricsProviderEnabledPromise = apiFetch("/api/config", { cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error(`Feature configuration returned HTTP ${response.status}`);
        const config = (await response.json()) as { lyrics_provider_lrclib?: unknown };
        return config.lyrics_provider_lrclib !== false;
      })
      .catch((error: unknown) => {
        console.warn("Could not load lyrics provider configuration; using the default enabled state.", error);
        return true;
      });
  }
  return lyricsProviderEnabledPromise;
}

function readBrowserLyricsCache(trackId: string): LyricsData | null {
  try {
    const raw = window.localStorage.getItem(`${LYRICS_CACHE_PREFIX}${trackId}`);
    if (!raw) return null;
    const cached = JSON.parse(raw) as { savedAt?: unknown; lyrics?: unknown };
    if (
      typeof cached.savedAt !== "number" ||
      Date.now() - cached.savedAt > LYRICS_CACHE_TTL_MS ||
      typeof cached.lyrics !== "object" ||
      cached.lyrics === null
    ) {
      window.localStorage.removeItem(`${LYRICS_CACHE_PREFIX}${trackId}`);
      return null;
    }
    const lyrics = cached.lyrics as LyricsData;
    if (!["online-synced", "online-plain"].includes(lyrics.source)) return null;
    if (
      (lyrics.text !== undefined && typeof lyrics.text !== "string") ||
      (lyrics.lines !== undefined &&
        (!Array.isArray(lyrics.lines) ||
          !lyrics.lines.every(
            (line) =>
              typeof line?.time === "number" &&
              typeof line?.text === "string",
          )))
    ) {
      window.localStorage.removeItem(`${LYRICS_CACHE_PREFIX}${trackId}`);
      return null;
    }
    return lyrics;
  } catch (error) {
    console.warn("Could not read the browser lyrics cache.", error);
    return null;
  }
}

function clearBrowserLyricsCache(trackId: string): void {
  try {
    window.localStorage.removeItem(`${LYRICS_CACHE_PREFIX}${trackId}`);
  } catch (error) {
    console.warn("Could not clear the browser lyrics cache.", error);
  }
}

function writeBrowserLyricsCache(trackId: string, lyrics: LyricsData): void {
  if (!["online-synced", "online-plain"].includes(lyrics.source)) return;
  try {
    window.localStorage.setItem(
      `${LYRICS_CACHE_PREFIX}${trackId}`,
      JSON.stringify({ savedAt: Date.now(), lyrics }),
    );
  } catch (error) {
    console.warn("Could not cache fetched lyrics in this browser.", error);
  }
}

function parseLrc(value: string): TimedLine[] {
  const lines: TimedLine[] = [];
  const stamp = /\[(\d{1,2}):(\d{2}(?:[.:]\d{1,3})?)\]/g;
  let offsetMs = 0;
  for (const raw of value.split(/\r?\n/)) {
    const offset = raw.match(/^\s*\[offset\s*:\s*([+-]?\d+)\s*\]\s*$/i);
    if (offset) {
      offsetMs = Number(offset[1]) || 0;
      continue;
    }
    const matches = [...raw.matchAll(stamp)];
    if (!matches.length) continue;
    const text = raw.replace(stamp, "").trim();
    for (const match of matches) {
      const seconds = Number(match[2].replace(":", "."));
      if (!Number.isFinite(seconds)) continue;
      lines.push({
        time: Math.max(0, (Number(match[1]) * 60 + seconds) * 1000 + offsetMs),
        text,
      });
    }
  }
  return lines.sort((left, right) => left.time - right.time);
}

function cleanTitle(value: string): string {
  return value
    .replace(/\s*[\[(]\s*(?:feat(?:uring)?\.?|ft\.?|with)\s+[^\])]*[\])]/gi, "")
    .replace(/\s+(?:feat(?:uring)?\.?|ft\.?|with)\s+.+$/gi, "")
    .replace(/\s*[\[(][^\])]*&[^\])]*[\])]/g, "")
    .replace(/\s*[\[(]\s*(?:official\s+)?(?:lyric\s+)?(?:music\s+)?(?:video|audio)\s*[\])]/gi, "")
    .trim();
}

function normalized(value: string): string {
  return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}

function activeLine(lines: TimedLine[], timeMs: number): number {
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

function stampToLrc(lines: TimedLine[]): string {
  return lines
    .map(({ time, text }) => {
      const seconds = Math.max(0, time / 1000);
      const minutes = Math.floor(seconds / 60);
      const remainder = (seconds % 60).toFixed(2).padStart(5, "0");
      return `[${String(minutes).padStart(2, "0")}:${remainder}]${text}`;
    })
    .join("\n");
}

export function parseLyricsText(value: string, source: string): LyricsData {
  const lines = parseLrc(value);
  return lines.length ? { source, lines } : { source, text: value };
}

export async function lookupLyrics(
  track: TrackRecord,
  signal: AbortSignal,
  options: { forceRefresh?: boolean } = {},
): Promise<LyricsData> {
  if (track.customLyrics?.trim()) return parseLyricsText(track.customLyrics, "custom");
  const cached = options.forceRefresh ? null : readBrowserLyricsCache(track.id);
  if (cached) return cached;
  if (!(await isLrclibEnabled())) return { source: "disabled" };

  const embeddedController = new AbortController();
  const onlineController = new AbortController();
  const abortLookups = () => {
    embeddedController.abort();
    onlineController.abort();
  };
  if (signal.aborted) {
    abortLookups();
  } else {
    signal.addEventListener("abort", abortLookups, { once: true });
  }

  type LookupResult =
    | { source: "embedded"; lyrics: LyricsData | null }
    | { source: "online"; lyrics: LyricsData }
    | { source: "embedded-error" | "online-error"; error: unknown };
  const embeddedLookup: Promise<LookupResult> = readEmbeddedLyrics(
    track.id,
    embeddedController.signal,
  ).then(
    (lyrics) => ({ source: "embedded", lyrics }),
    (error: unknown) => ({ source: "embedded-error", error }),
  );
  const onlineLookup: Promise<LookupResult> = lookupOnlineLyrics(
    track,
    onlineController.signal,
  ).then(
    (lyrics) => ({ source: "online", lyrics }),
    (error: unknown) => ({ source: "online-error", error }),
  );

  const hasLyrics = (result: LookupResult): result is
    | { source: "embedded"; lyrics: LyricsData }
    | { source: "online"; lyrics: LyricsData } =>
    (result.source === "embedded" && result.lyrics !== null) ||
    (result.source === "online" && result.lyrics.source !== "none");

  try {
    const first = await Promise.race([embeddedLookup, onlineLookup]);
    if (signal.aborted) throw new DOMException("Lyrics lookup aborted.", "AbortError");
    if (hasLyrics(first)) {
      if (first.source === "embedded") onlineController.abort();
      else embeddedController.abort();
      return first.lyrics;
    }

    const second = first.source === "embedded" || first.source === "embedded-error"
      ? await onlineLookup
      : await embeddedLookup;
    if (signal.aborted) throw new DOMException("Lyrics lookup aborted.", "AbortError");
    if (hasLyrics(second)) return second.lyrics;

    const onlineError = first.source === "online-error"
      ? first.error
      : second.source === "online-error"
        ? second.error
        : null;
    if (onlineError !== null) throw onlineError;
    return { source: "none" };
  } finally {
    signal.removeEventListener("abort", abortLookups);
    abortLookups();
  }
}

async function lookupOnlineLyrics(
  track: TrackRecord,
  signal: AbortSignal,
): Promise<LyricsData> {

  const leadArtist = track.artist.split(/[,;/]|\b(?:feat(?:uring)?|ft\.?|with)\b/i)[0]?.trim();
  const title = cleanTitle(track.title);
  if (!title || !leadArtist || /^unknown artist$/i.test(leadArtist)) return { source: "none" };

  type LrclibEntry = Record<string, unknown>;
  const leadOf = (value: string) => value.split(/[,;/]|\b(?:feat(?:uring)?|ft\.?|with)\b/i)[0]?.trim() ?? "";
  const titleKey = normalized(title);
  const artistKey = normalized(leadArtist);
  const albumKey = normalized(track.album);
  const durationTolerance = 3;

  const sameSong = (entry: LrclibEntry) => {
    const entryAlbum = normalized(String(entry.albumName ?? ""));
    const hasAlbum = (value: string) =>
      value.length > 0 && !/^(?:unknown(?: album)?|null|none)$/i.test(value);
    return (
      normalized(cleanTitle(String(entry.trackName ?? ""))) === titleKey &&
      normalized(leadOf(String(entry.artistName ?? ""))) === artistKey &&
      (!hasAlbum(albumKey) ||
        !hasAlbum(entryAlbum) ||
        albumKey === entryAlbum)
    );
  };
  const durationDelta = (entry: LrclibEntry) =>
    typeof entry.duration === "number" && entry.duration > 0
      ? Math.abs(entry.duration - track.duration)
      : Number.POSITIVE_INFINITY;
  const within = (entry: LrclibEntry, tolerance: number) =>
    track.duration > 0 && durationDelta(entry) <= tolerance;
  const hasSynced = (entry: LrclibEntry) => {
    if (typeof entry.syncedLyrics !== "string" || !track.duration) return false;
    const lines = parseLrc(entry.syncedLyrics);
    return (
      lines.length > 0 &&
      lines.every((line) => line.time <= (track.duration + durationTolerance) * 1000)
    );
  };
  const hasPlain = (entry: LrclibEntry) =>
    typeof entry.plainLyrics === "string" && entry.plainLyrics.trim().length > 0;
  const closest = (entries: LrclibEntry[]) =>
    [...entries].sort((left, right) => durationDelta(left) - durationDelta(right))[0] ?? null;

  const query = new URLSearchParams({
    track_name: title,
    artist_name: leadArtist,
    ...(track.album && !/^unknown album$/i.test(track.album) ? { album_name: track.album } : {}),
    ...(track.duration > 0 ? { duration: String(Math.round(track.duration)) } : {}),
  });
  const requestOptions: RequestInit = {
    cache: "no-store",
    signal,
    headers: { "Lrclib-Client": "Vervfy/1.0 (https://github.com/samvitorsilva/Vervfy)" },
  };
  const response = await fetch(`/api/lyrics/lrclib/get?${query}`, requestOptions);
  let providerUnavailable = response.status === 429 || response.status >= 500;
  let exact: LrclibEntry | null = response.ok ? ((await response.json()) as LrclibEntry) : null;
  if (exact && !(sameSong(exact) && within(exact, durationTolerance))) exact = null;
  if (exact?.instrumental === true) return { source: "none" };

  const pool: LrclibEntry[] = exact ? [exact] : [];
  const pickBest = (): LrclibEntry | null => {
    const usable = pool.filter((entry) => entry.instrumental !== true);
    return (
      closest(usable.filter((entry) => hasSynced(entry) && within(entry, durationTolerance))) ??
      closest(usable.filter((entry) => hasPlain(entry) && within(entry, durationTolerance)))
    );
  };
  const hasTimedChoice = () => {
    const best = pickBest();
    return best !== null && hasSynced(best);
  };

  // Avoid searching for an alternate recording when the exact result has valid timestamps.
  if (!hasTimedChoice()) {
    const searches = [
      new URLSearchParams({ track_name: title, artist_name: leadArtist }),
      new URLSearchParams({ q: `${leadArtist} ${title}` }),
    ];
    const seen = new Set<unknown>(pool.map((entry) => entry.id));
    const searchResponses = await Promise.all(
      searches.map((search) =>
        fetch(`/api/lyrics/lrclib/search?${search}`, requestOptions),
      ),
    );
    let searchSucceeded = false;
    for (const searchResponse of searchResponses) {
      if (!searchResponse.ok) {
        providerUnavailable ||= searchResponse.status === 429 || searchResponse.status >= 500;
        continue;
      }
      searchSucceeded = true;
      const results: unknown = await searchResponse.json();
      if (Array.isArray(results)) {
        for (const entry of results as LrclibEntry[]) {
          if (!sameSong(entry) || (entry.id !== undefined && seen.has(entry.id))) continue;
          seen.add(entry.id);
          pool.push(entry);
        }
      }
    }
    if (!searchSucceeded && providerUnavailable) {
      throw new Error("Lyrics provider is temporarily unavailable.");
    }
  }

  const candidate = pickBest();
  if (!candidate) return { source: "none" };
  const synced = typeof candidate.syncedLyrics === "string" ? candidate.syncedLyrics.trim() : "";
  const plain = typeof candidate.plainLyrics === "string" ? candidate.plainLyrics.trim() : "";
  const parsedSynced = synced ? parseLrc(synced) : [];
  const correctionMs = LRCLIB_SYNC_CORRECTIONS_MS.get(
    `${artistKey}|${titleKey}`,
  ) ?? 0;
  const result = parsedSynced.length
    ? {
        source: "online-synced",
        lines: parsedSynced.map((line) => ({
          ...line,
          time: line.time + correctionMs,
        })),
      }
    : plain
      ? { source: "online-plain", text: plain }
      : { source: "none" };
  writeBrowserLyricsCache(track.id, result);
  return result;
}

function startsNewVerse(lines: TimedLine[], index: number): boolean {
  return index > 0 && lines[index].time - lines[index - 1].time >= 6_000;
}

function formatTime(value: number): string {
  const seconds = Number.isFinite(value) ? Math.max(0, Math.floor(value)) : 0;
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function PlayerIcon({ name }: { name: "previous" | "next" | "play" | "pause" | "shuffle" | "repeat" }) {
  const paths = {
    previous: <><path d="M6 5v14M18 6 8 12l10 6V6Z" /></>,
    next: <><path d="M18 5v14M6 6l10 6-10 6V6Z" /></>,
    play: <path d="m8 5 11 7-11 7V5Z" />,
    pause: <><path d="M8 5v14M16 5v14" /></>,
    shuffle: <><path d="M3 6h3.2l7.2 11H21M17.5 4.5 21 6.5l-3.5 2M3 17.5h3.2l3.2-4.9M17.5 19.5 21 17.5l-3.5-2" /></>,
    repeat: <><path d="m17 3.5 3.5 3.5-3.5 3.5M4 11.5V9.2a3.7 3.7 0 0 1 3.7-3.7h12.8M7 20.5 3.5 17 7 13.5M20 12.5v2.3a3.7 3.7 0 0 1-3.7 3.7H3.5" /></>,
  };
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {paths[name]}
    </svg>
  );
}

export default function LyricsOverlay({
  track,
  currentTime,
  onClose,
  onOpenArtist,
  onToast,
  onPrevious,
  onNext,
  onTogglePlayback,
  onToggleShuffle,
  onToggleRepeat,
  shuffle,
  repeat,
  duration: remoteDuration,
  isPlaying: remotePlaying,
  remotePlayback = false,
  onSeek,
}: {
  track: TrackRecord;
  currentTime: number;
  onClose: () => void;
  onOpenArtist: (name: string) => void;
  onToast: (message: string) => void;
  onPrevious: () => void;
  onNext: () => void;
  onTogglePlayback: () => void;
  onToggleShuffle: () => void;
  onToggleRepeat: () => void;
  shuffle: boolean;
  repeat: RepeatMode;
  duration?: number;
  isPlaying?: boolean;
  remotePlayback?: boolean;
  onSeek?: (time: number) => void;
}) {
  const { t, translateError } = useLanguage();
  const setTrackLyrics = usePlayerStore((state) => state.setTrackLyrics);
  const setCachedLyrics = usePlayerStore((state) => state.setCachedLyrics);
  const clearCachedLyrics = usePlayerStore((state) => state.clearCachedLyrics);
  const localIsPlaying = usePlayerStore((state) => state.isPlaying);
  const audioElement = usePlayerStore((state) => state.audioElement);
  const isPlaying = remotePlayback ? remotePlaying === true : localIsPlaying;
  const cachedLyrics = usePlayerStore((state) => state.lyricsByTrack[track.id]);
  const [lyrics, setLyrics] = useState<LyricsData | null>(() =>
    track.customLyrics
      ? parseLyricsText(track.customLyrics, "custom")
      : cachedLyrics ?? null,
  );
  const [loading, setLoading] = useState<boolean>(
    () => !track.customLyrics && !cachedLyrics,
  );
  const [lookupFailed, setLookupFailed] = useState(false);
  const [lookupAttempt, setLookupAttempt] = useState(0);
  const [editorOpen, setEditorOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [savePending, setSavePending] = useState(false);
  const [syncLines, setSyncLines] = useState<TimedLine[] | null>(null);
  const [syncText, setSyncText] = useState<string[]>([]);
  const [remoteElapsed, setRemoteElapsed] = useState(0);
  const remoteClockRef = useRef({ trackId: track.id, position: currentTime, updatedAt: 0 });
  const lyricsViewportRef = useRef<HTMLDivElement>(null);
  const lyricsTrackRef = useRef<HTMLDivElement>(null);
  const seekingPointerRef = useRef<{ pointerId: number; wasPlaying: boolean } | null>(null);
  const [scrubbingTime, setScrubbingTime] = useState<number | null>(null);
  const smoothTimeRef = useRef(currentTime);
  const [smoothCurrentTime, setSmoothCurrentTime] = useState(currentTime);
  const activeTrack = track;

  // `timeupdate` fires only a few times per second. While this view is open,
  // sample the audio clock on animation frames so timed lyrics switch right on
  // their cue, including after a seek.
  useEffect(() => {
    if (remotePlayback || !audioElement || !localIsPlaying) return;
    let frame = 0;
    let lastUiUpdate = 0;
    let previousLineIndex = lyrics?.lines
      ? activeLine(lyrics.lines, smoothTimeRef.current * 1000)
      : -1;
    const update = (timestamp: number) => {
      const nextTime = audioElement.currentTime;
      if (Number.isFinite(nextTime) && Math.abs(nextTime - smoothTimeRef.current) >= 0.005) {
        const nextLineIndex = lyrics?.lines
          ? activeLine(lyrics.lines, nextTime * 1000)
          : -1;
        if (nextLineIndex !== previousLineIndex || timestamp - lastUiUpdate >= 100) {
          smoothTimeRef.current = nextTime;
          setSmoothCurrentTime(nextTime);
          previousLineIndex = nextLineIndex;
          lastUiUpdate = timestamp;
        }
      }
      frame = requestAnimationFrame(update);
    };
    frame = requestAnimationFrame(update);
    return () => cancelAnimationFrame(frame);
  }, [audioElement, localIsPlaying, lyrics?.lines, remotePlayback]);

  useEffect(() => {
    if (!remotePlayback) return;
    const now = performance.now();
    const previous = remoteClockRef.current;
    const estimate = previous.trackId === track.id
      ? previous.position + (isPlaying && previous.updatedAt ? (now - previous.updatedAt) / 1000 : 0)
      : currentTime;
    // Connect sends periodic position snapshots. Keep the lyric clock continuous
    // across those snapshots, while treating larger changes as an intentional seek.
    const carry = previous.trackId === track.id && Math.abs(currentTime - estimate) < 2.5
      ? Math.max(0, estimate - currentTime)
      : 0;
    remoteClockRef.current = { trackId: track.id, position: currentTime + carry, updatedAt: now };
    setRemoteElapsed(carry);
    if (!isPlaying) return;
    const interval = window.setInterval(() => {
      const elapsed = carry + (performance.now() - now) / 1000;
      remoteClockRef.current = { trackId: track.id, position: currentTime + elapsed, updatedAt: performance.now() };
      setRemoteElapsed(elapsed);
    }, 50);
    return () => window.clearInterval(interval);
  }, [currentTime, isPlaying, remotePlayback, track.id]);

  const lyricCurrentTime = scrubbingTime ?? (remotePlayback
    ? currentTime + remoteElapsed
    : audioElement && isPlaying ? smoothCurrentTime : currentTime);

  useEffect(() => {
    const currentTrack = track;
    const cached = cachedLyrics;
    if (
      currentTrack.customLyrics ||
      (cached && cached.source !== "online-plain")
    ) return;

    let cancelled = false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 6000);
    const storeLyrics = (value: LyricsData) => {
      if (cancelled) return;
      setCachedLyrics(currentTrack.id, value);
      setLyrics(value);
      setLookupFailed(false);
    };
    async function lookup() {
      setLoading(true);
      setLookupFailed(false);
      try {
        const found = await lookupLyrics(currentTrack, controller.signal, {
          forceRefresh: lookupAttempt > 0 || cached?.source === "online-plain",
        });
        if (
          found.source === "online-plain" &&
          cached?.source === "online-plain"
        ) {
          setLyrics(cached);
        } else if (found.source !== "none" && found.source !== "disabled") {
          storeLyrics(found);
        } else if (!cached) {
          storeLyrics(found);
        }
      } catch {
        if (!cancelled) {
          console.warn("Lyrics lookup failed; retry is available.");
          if (!cached) setLyrics({ source: "none" });
          setLookupFailed(true);
        }
      } finally {
        clearTimeout(timeout);
        if (!cancelled) setLoading(false);
      }
    }
    void lookup();
    return () => {
      cancelled = true;
      controller.abort();
      clearTimeout(timeout);
    };
  }, [cachedLyrics, lookupAttempt, track, setCachedLyrics]);

  const lineIndex = useMemo(
    () => (lyrics?.lines ? activeLine(lyrics.lines, lyricCurrentTime * 1000) : -1),
    [lyrics, lyricCurrentTime],
  );
  useEffect(() => {
    const viewport = lyricsViewportRef.current;
    const lyricTrack = lyricsTrackRef.current;
    if (!viewport || !lyricTrack) return;
    const line = lyricTrack.children[Math.max(0, lineIndex)];
    if (!(line instanceof HTMLElement)) return;
    const offset = viewport.clientHeight / 2 - line.offsetTop - line.offsetHeight / 2;
    lyricTrack.style.transform = `translate3d(0, ${offset}px, 0)`;
  }, [lineIndex, lyrics]);
  const playbackDuration = remotePlayback
    ? remoteDuration ?? activeTrack.duration
    : audioElement && Number.isFinite(audioElement.duration) ? audioElement.duration : 0;
  const progress = playbackDuration > 0
    ? Math.max(0, Math.min(100, (lyricCurrentTime / playbackDuration) * 100))
    : 0;

  function timeAtPosition(clientX: number, element: HTMLDivElement): number {
    const bounds = element.getBoundingClientRect();
    const ratio = bounds.width
      ? Math.max(0, Math.min(1, (clientX - bounds.left) / bounds.width))
      : 0;
    return ratio * playbackDuration;
  }

  function beginSeek(event: ReactPointerEvent<HTMLDivElement>) {
    const audio = usePlayerStore.getState().audioElement;
    if ((!remotePlayback && !audio) || !playbackDuration || !event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    seekingPointerRef.current = { pointerId: event.pointerId, wasPlaying: !remotePlayback && Boolean(audio && !audio.paused) };
    event.currentTarget.setPointerCapture(event.pointerId);
    setScrubbingTime(timeAtPosition(event.clientX, event.currentTarget));
    if (!remotePlayback && audio && !audio.paused) audio.pause();
  }

  function continueSeek(event: ReactPointerEvent<HTMLDivElement>) {
    if (seekingPointerRef.current?.pointerId !== event.pointerId) return;
    setScrubbingTime(timeAtPosition(event.clientX, event.currentTarget));
  }

  function finishSeek(event: ReactPointerEvent<HTMLDivElement>) {
    const drag = seekingPointerRef.current;
    const audio = usePlayerStore.getState().audioElement;
    if ((!remotePlayback && !audio) || !drag || drag.pointerId !== event.pointerId) return;
    seekToTime(timeAtPosition(event.clientX, event.currentTarget));
    seekingPointerRef.current = null;
    setScrubbingTime(null);
    if (drag.wasPlaying) onTogglePlayback();
  }

  function cancelSeek(event: ReactPointerEvent<HTMLDivElement>) {
    const drag = seekingPointerRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    seekingPointerRef.current = null;
    setScrubbingTime(null);
    if (drag.wasPlaying) onTogglePlayback();
  }

  function seekToTime(time: number) {
    const nextTime = Math.max(0, Math.min(playbackDuration, time));
    if (remotePlayback) onSeek?.(nextTime);
    else {
      const audio = usePlayerStore.getState().audioElement;
      if (!audio) return;
      const controller = getPlaybackController();
      if (controller) controller.seekTo(nextTime);
      else audio.currentTime = nextTime;
    }
  }

  function seekByKeyboard(event: ReactKeyboardEvent<HTMLDivElement>) {
    const audio = usePlayerStore.getState().audioElement;
    if ((!remotePlayback && !audio) || !playbackDuration) return;
    const offsets: Record<string, number> = {
      ArrowLeft: -5,
      ArrowRight: 5,
      Home: -playbackDuration,
      End: playbackDuration,
    };
    const offset = offsets[event.key];
    if (offset === undefined) return;
    event.preventDefault();
    seekToTime(lyricCurrentTime + offset);
  }

  function retryLyricsLookup() {
    clearCachedLyrics(activeTrack.id);
    clearBrowserLyricsCache(activeTrack.id);
    setLyrics(null);
    setLookupFailed(false);
    setLoading(true);
    setLookupAttempt((attempt) => attempt + 1);
  }

  async function saveLyrics(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = draft.trim();
    if (!value) {
      onToast(t("Paste some lyrics first."));
      return;
    }
    setSavePending(true);
    try {
      const savedResponse = await apiFetch(
        `/api/tracks/${encodeURIComponent(activeTrack.id)}/lyrics`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ lyrics: value }),
        },
        { csrf: true, retryCsrfOnForbidden: true },
      );
      await expectOk(savedResponse);
      const result = (await savedResponse.json()) as { custom_lyrics: string };
      setTrackLyrics(activeTrack.id, result.custom_lyrics);
      setLyrics(parseLyricsText(result.custom_lyrics, "custom"));
      setDraft(result.custom_lyrics);
      setEditorOpen(false);
      setSyncLines(null);
      onToast(t("Lyrics saved."));
    } catch (error) {
      onToast(translateError(error instanceof Error ? error.message : "", "Could not save lyrics."));
    } finally {
      setSavePending(false);
    }
  }

  function beginSync() {
    if (remotePlayback) return;
    const lines = lyrics?.lines?.length ? lyrics.lines : null;
    const text = lines
      ? lines.filter((line) => line.text.trim()).map((line) => line.text.trim())
      : (lyrics?.text ?? activeTrack.customLyrics ?? "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    if (!text.length) {
      onToast(t("Add lyrics before syncing them."));
      return;
    }
    setSyncText(text);
    setSyncLines(lines ? lines.filter((line) => line.text.trim()).map((line) => ({ ...line })) : text.map((line) => ({ time: -1, text: line })));
  }

  function stampLine(index: number) {
    const audio = usePlayerStore.getState().audioElement;
    if (!audio || !syncLines) return;
    const next = syncLines.map((line, lineIndex) =>
      lineIndex === index ? { ...line, time: Math.round(audio.currentTime * 1000) } : line,
    );
    setSyncLines(next);
  }

  async function saveSyncedLyrics() {
    if (!syncLines || syncLines.some((line) => line.time < 0)) return;
    if (syncLines.some((line, index) => index > 0 && line.time < syncLines[index - 1].time)) {
      onToast(t("Lyrics must be tapped in song order. Correct the out-of-order line."));
      return;
    }
    const value = stampToLrc(syncLines.map((line, index) => ({ ...line, text: syncText[index] })));
    setDraft(value);
    setSavePending(true);
    try {
      const response = await apiFetch(
        `/api/tracks/${encodeURIComponent(activeTrack.id)}/lyrics`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ lyrics: value }),
        },
        { csrf: true, retryCsrfOnForbidden: true },
      );
      await expectOk(response);
      const result = (await response.json()) as { custom_lyrics: string };
      setTrackLyrics(activeTrack.id, result.custom_lyrics);
      setLyrics(parseLyricsText(result.custom_lyrics, "custom-synced"));
      setDraft(result.custom_lyrics);
      setSyncLines(null);
      onToast(t("Lyrics synced to the track."));
    } catch (error) {
      onToast(translateError(error instanceof Error ? error.message : "", "Could not save synced lyrics."));
    } finally {
      setSavePending(false);
    }
  }

  const sourceName: Record<string, string> = {
    sylt: "Synced lyrics",
    uslt: "Lyrics",
    custom: "Pasted lyrics",
    "custom-synced": "Synced · adjusted",
    "online-synced": "Synced · LRCLIB",
    "online-plain": "Lyrics · LRCLIB",
    disabled: t("LRCLIB disabled"),
  };
  const lrclibDisabled = lyrics?.source === "disabled";

  return (
    <Modal open onDismiss={onClose} className="lyrics-overlay open" role="dialog" aria-modal="true" aria-label={t("Lyrics")}>
      <div className="lyrics-bg" style={{ backgroundImage: `url("${activeTrack.coverUrl}"), radial-gradient(circle at 50% 40%, var(--ink), var(--bg-2) 75%)` }} />
      <header className="lyrics-topbar">
        <button className="lyrics-close" type="button" aria-label={t("Close lyrics")} onClick={onClose}>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"><path d="m6 9 6 6 6-6" /></svg>
        </button>
        <div className="lyrics-topbar-title"><span>{t("NOW PLAYING")}</span><strong>{activeTrack.title}</strong></div>
        <button className="lyrics-edit-top" type="button" onClick={() => { setDraft(activeTrack.customLyrics ?? lyrics?.text ?? ""); setEditorOpen(true); }}>{t("Edit lyrics")}</button>
      </header>
      <div className="lyrics-stage">
        <div className="lyrics-side">
          <div className="lyrics-art"><ResilientImage key={activeTrack.coverUrl} src={activeTrack.coverUrl} fallbackSrc={LYRICS_FALLBACK_COVER} /></div>
          <div className="lyrics-meta">
            <div className="t">{activeTrack.title}</div>
            <div className="a">
              {artistNames(activeTrack).map((name, index) => (
                <Fragment key={name}>
                  {index > 0 ? <span className="artist-sep">, </span> : null}
                  <button className="artist-link" type="button" onClick={() => onOpenArtist(name)}>
                    {name}
                  </button>
                </Fragment>
              ))}
            </div>
            <div className="lyrics-album">{activeTrack.album}</div>
          </div>
          {lyrics && sourceName[lyrics.source] ? <div className="lyrics-source">{sourceName[lyrics.source]}</div> : null}
        </div>

        <div
          className={`lyrics-viewport${!syncLines && !editorOpen && (!lyrics || (!lyrics.lines?.length && !lyrics.text)) ? " lyrics-viewport-empty" : ""}`}
          ref={lyricsViewportRef}
        >
          {syncLines ? (
            <div className="lyrics-sync-editor">
              <div className="lyrics-editor-heading"><h3>{t("Sync lyrics to audio")}</h3><p>{t("Start playback, then tap each line when it is sung.")}</p></div>
              <div className="lyrics-sync-clock">{t("Playback")}: <strong>{formatTime(lyricCurrentTime)}</strong></div>
              <div className="lyrics-sync-lines">
                {syncLines.map((line, index) => <button type="button" className={`lyrics-sync-line${line.time >= 0 ? " stamped" : ""}`} key={`${index}-${line.text}`} onClick={() => stampLine(index)}><span className="lyrics-sync-line-time">{line.time < 0 ? t("Tap at this line") : formatTime(line.time / 1000)}</span><span>{syncText[index]}</span></button>)}
              </div>
              <div className="lyrics-editor-actions"><button className="btn" type="button" onClick={() => setSyncLines(null)}>{t("Back")}</button><button className="btn" type="button" onClick={() => {
                const audio = usePlayerStore.getState().audioElement;
                if (audio) {
                  const controller = getPlaybackController();
                  if (controller) {
                    controller.seekTo(0);
                    controller.startTrack(activeTrack.id);
                  } else {
                    audio.currentTime = 0;
                    void audio.play();
                  }
                }
              }}>{t("Play from start")}</button><button className="btn btn-primary" type="button" disabled={savePending || syncLines.some((line) => line.time < 0)} onClick={() => void saveSyncedLyrics()}>{t("Save synced lyrics")}</button></div>
            </div>
          ) : editorOpen ? (
            <form className="lyrics-editor" onSubmit={saveLyrics}>
              <div className="lyrics-editor-heading"><h3>{t("Add lyrics")}</h3><p>{activeTrack.title} · {activeTrack.artist}</p></div>
              <textarea className="lyrics-input" aria-label={t("Lyrics")} value={draft} onChange={(event) => setDraft(event.target.value)} placeholder={t("Paste plain lyrics or timestamped LRC lyrics here…")} />
              <div className="lyrics-editor-actions"><button className="btn" type="button" onClick={() => setEditorOpen(false)}>{t("Cancel")}</button><button className="btn btn-primary" type="submit" disabled={savePending}>{savePending ? t("Saving…") : t("Save lyrics")}</button></div>
            </form>
          ) : loading && !lyrics?.lines?.length && !lyrics?.text ? (
            <div className="lyrics-empty lyrics-skeleton" aria-label={t("Searching for lyrics…")} aria-busy="true">
              <div className="lyrics-skeleton-lines" aria-hidden="true">
                {[94, 72, 86, 61, 78].map((width, index) => (
                  <span className="app-skeleton-block" key={index} style={{ width: `${width}%` }} />
                ))}
              </div>
            </div>
          ) : lyrics?.lines?.length ? (
            <div className="lyrics-track" ref={lyricsTrackRef}>
              {lyrics.lines.map((line, index) => <button className={`lyrics-line${index === lineIndex ? " active" : ""}${index < lineIndex ? " past" : ""}${startsNewVerse(lyrics.lines ?? [], index) ? " verse-start" : ""}`} type="button" key={`${line.time}-${index}`} onClick={() => {
                seekToTime(line.time / 1000);
              }}>{line.text || "\u00a0"}</button>)}
            </div>
          ) : lyrics?.text ? (
            <div className="lyrics-plain"><p>{lyrics.text}</p>{lyrics.source === "online-plain" ? <button className="btn lyrics-sync-btn" type="button" onClick={retryLyricsLookup}>{t("Retry lyrics")}</button> : null}{!remotePlayback ? <button className="btn btn-primary lyrics-sync-btn" type="button" onClick={beginSync}>{t("Sync to audio")}</button> : null}<button className="btn lyrics-sync-btn" type="button" onClick={() => setEditorOpen(true)}>{t("Edit lyrics")}</button></div>
          ) : (
            <div className="lyrics-empty"><div className="empty-orb" /><h3>{lookupFailed ? t("Couldn't load lyrics. Tap to retry.") : t(lrclibDisabled ? "Lyrics lookup is disabled." : "No lyrics available")}</h3><p>{t(lrclibDisabled ? "Only your own pasted lyrics are shown." : lookupFailed ? "The lyrics service is temporarily unavailable. Please try again." : "Lyrics aren’t available from our provider yet. You can add your own.")}</p>{!lrclibDisabled ? <button className="btn lyrics-paste-btn" type="button" onClick={retryLyricsLookup}>{t("Retry lyrics")}</button> : null}<button className="btn btn-primary lyrics-paste-btn" type="button" onClick={() => { setDraft(activeTrack.customLyrics ?? ""); setEditorOpen(true); }}>{t("Paste lyrics")}</button></div>
          )}
        </div>
      </div>
      <div className="lyrics-player">
        <div className="lyrics-player-track">
          <ResilientImage key={activeTrack.coverUrl} src={activeTrack.coverUrl} fallbackSrc={LYRICS_FALLBACK_COVER} />
          <span><strong>{activeTrack.title}</strong><small>{activeTrack.artist}</small></span>
        </div>
        <div className="lyrics-player-seek">
          <span className="lyrics-player-time">{formatTime(lyricCurrentTime)}</span>
          <div
            className="seek"
            role="slider"
            tabIndex={playbackDuration ? 0 : -1}
            aria-label={t("Track progress")}
            aria-valuemin={0}
            aria-valuemax={playbackDuration}
            aria-valuenow={lyricCurrentTime}
            aria-valuetext={`${formatTime(lyricCurrentTime)} of ${formatTime(playbackDuration)}`}
            onPointerDown={beginSeek}
            onPointerMove={continueSeek}
            onPointerUp={finishSeek}
            onPointerCancel={cancelSeek}
            onKeyDown={seekByKeyboard}
          >
            <div className="seek-track"><div className="seek-fill" style={{ width: `${progress}%` }} /></div>
            <div className="seek-thumb" style={{ left: `${progress}%` }} />
          </div>
          <span className="lyrics-player-time right">{formatTime(playbackDuration)}</span>
        </div>
        <div className="lyrics-player-controls">
          {!remotePlayback ? <button className={`tbtn lyrics-mode-button${shuffle ? " on" : ""}`} type="button" aria-label={t("Shuffle")} aria-pressed={shuffle} onClick={onToggleShuffle}><PlayerIcon name="shuffle" /></button> : null}
          <button className="tbtn" type="button" aria-label={t("Previous track")} onClick={onPrevious}><PlayerIcon name="previous" /></button>
          <button className="tbtn tbtn-play" type="button" aria-label={t(isPlaying ? "Pause" : "Play")} onClick={onTogglePlayback}><PlayerIcon name={isPlaying ? "pause" : "play"} /></button>
          <button className="tbtn" type="button" aria-label={t("Next track")} onClick={onNext}><PlayerIcon name="next" /></button>
          <button className={`tbtn lyrics-mode-button${repeat !== "off" ? " on" : ""}`} type="button" aria-label={t(`Repeat: ${repeat}`)} aria-pressed={repeat !== "off"} onClick={onToggleRepeat}><PlayerIcon name="repeat" />{repeat === "one" ? <small>1</small> : null}</button>
        </div>
        <button className="lyrics-edit-control" type="button" onClick={() => { setDraft(activeTrack.customLyrics ?? lyrics?.text ?? ""); setEditorOpen(true); }}>{t("Edit lyrics")}</button>
      </div>
    </Modal>
  );
}
