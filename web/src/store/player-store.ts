"use client";

import { create } from "zustand";
import { changeView } from "@/lib/ui/view-navigation";

export type RepeatMode = "off" | "all" | "one";
export type PlaybackStatus = "playing" | "buffering" | "paused" | "failed";
export type LibraryView =
  | "library"
  | "offline"
  | "favorites"
  | "playlists"
  | "recap"
  | "artists"
  | "account"
  | `playlist:${string}`
  | `artist:${string}`;
export type ListMode = "grid" | "list";

export interface TrackRecord {
  id: string;
  title: string;
  artist: string;
  album: string;
  duration: number;
  hasCover?: boolean;
  coverUrl: string;
  streamUrl: string;
  leaseUrl?: string | null;
  coverSource?:
    | "embedded"
    | "upload"
    | "user"
    | "musicbrainz"
    | "audiodb"
    | "generated"
    | "placeholder"
    | "unknown";
  offlineUrl?: string | null;
  offline?: boolean;
  remoteCoverUrl?: string;
  favorite: boolean;
  customLyrics?: string | null;
}

export interface CachedLyrics {
  source: string;
  lines?: { time: number; text: string }[];
  text?: string;
}

export interface PlaylistRecord {
  id: string;
  name: string;
  trackIds: string[];
  lastPlayedAt?: number | null;
}

interface PlayerStore {
  audioElement: HTMLAudioElement | null;
  tracks: TrackRecord[];
  lyricsByTrack: Record<string, CachedLyrics>;
  playlists: PlaylistRecord[];
  queue: string[];
  queueIndex: number;
  view: LibraryView;
  search: string;
  listMode: ListMode;
  repeat: RepeatMode;
  shuffle: boolean;
  isPlaying: boolean;
  playbackStatus: PlaybackStatus;
  sleepTimerEndsAt: number | null;
  sleepTimerEndTrackId: string | null;
  crossfadeEnabled: boolean;
  crossfadeSeconds: number;
  setAudioElement: (audioElement: HTMLAudioElement | null) => void;
  setTracks: (tracks: TrackRecord[]) => void;
  setLibraryMeta: (favorites: string[], playlists: PlaylistRecord[]) => void;
  setQueue: (queue: string[], queueIndex: number) => void;
  setQueueIndex: (queueIndex: number) => void;
  setView: (view: LibraryView) => void;
  setSearch: (search: string) => void;
  setListMode: (listMode: ListMode) => void;
  setRepeat: (repeat: RepeatMode) => void;
  setShuffle: (shuffle: boolean) => void;
  setPlaying: (isPlaying: boolean) => void;
  setPlaybackStatus: (playbackStatus: PlaybackStatus) => void;
  setSleepTimer: (endsAt: number | null, endTrackId: string | null) => void;
  setCrossfade: (enabled: boolean, seconds: number) => void;
  toggleFavorite: (trackId: string) => void;
  setPlaylists: (playlists: PlaylistRecord[]) => void;
  setTrackLyrics: (trackId: string, lyrics: string) => void;
  setCachedLyrics: (trackId: string, lyrics: CachedLyrics) => void;
  clearCachedLyrics: (trackId: string) => void;
  resetAccountState: () => void;
}

export const usePlayerStore = create<PlayerStore>((set) => ({
  audioElement: null,
  tracks: [],
  lyricsByTrack: {},
  playlists: [],
  queue: [],
  queueIndex: -1,
  view: "library",
  search: "",
  listMode: "grid",
  repeat: "off",
  shuffle: false,
  isPlaying: false,
  playbackStatus: "paused",
  sleepTimerEndsAt: null,
  sleepTimerEndTrackId: null,
  crossfadeEnabled: false,
  crossfadeSeconds: 3,
  setAudioElement: (audioElement) => set({ audioElement }),
  setTracks: (tracks) => set({ tracks }),
  setLibraryMeta: (favorites, playlists) => {
    const favoriteIds = new Set(favorites);
    set((state) => ({
      tracks: state.tracks.map((track) => ({
        ...track,
        favorite: favoriteIds.has(track.id),
      })),
      playlists,
    }));
  },
  setQueue: (queue, queueIndex) => set({ queue, queueIndex }),
  setQueueIndex: (queueIndex) => set({ queueIndex }),
  setView: (view) => changeView(() => set({ view })),
  setSearch: (search) => set({ search }),
  setListMode: (listMode) => {
    set({ listMode });
    if (typeof window !== "undefined") {
      try {
        window.localStorage.setItem("vervfy:list-mode", listMode);
      } catch (error) {
        console.warn("Could not save the list view preference in this browser.", error);
      }
    }
  },
  setRepeat: (repeat) => set({ repeat }),
  setShuffle: (shuffle) => set({ shuffle }),
  setPlaying: (isPlaying) => set({ isPlaying }),
  setPlaybackStatus: (playbackStatus) => set({ playbackStatus }),
  setSleepTimer: (sleepTimerEndsAt, sleepTimerEndTrackId) =>
    set({ sleepTimerEndsAt, sleepTimerEndTrackId }),
  setCrossfade: (crossfadeEnabled, crossfadeSeconds) => {
    const seconds = Number.isFinite(crossfadeSeconds)
      ? Math.max(1, Math.min(12, Math.round(crossfadeSeconds)))
      : 3;
    set({ crossfadeEnabled, crossfadeSeconds: seconds });
    if (typeof window !== "undefined") {
      try {
        window.localStorage.setItem("vervfy:crossfade", JSON.stringify({ enabled: crossfadeEnabled, seconds }));
      } catch { /* Keep the in-memory preference for this session. */ }
    }
  },
  toggleFavorite: (trackId) =>
    set((state) => ({
      tracks: state.tracks.map((track) =>
        track.id === trackId ? { ...track, favorite: !track.favorite } : track,
      ),
    })),
  setPlaylists: (playlists) => set({ playlists }),
  setTrackLyrics: (trackId, customLyrics) =>
    set((state) => ({
      tracks: state.tracks.map((track) =>
        track.id === trackId ? { ...track, customLyrics } : track,
      ),
    })),
  setCachedLyrics: (trackId, lyrics) =>
    set((state) => ({
      lyricsByTrack: { ...state.lyricsByTrack, [trackId]: lyrics },
    })),
  clearCachedLyrics: (trackId) =>
    set((state) => {
      const lyricsByTrack = { ...state.lyricsByTrack };
      delete lyricsByTrack[trackId];
      return { lyricsByTrack };
    }),
  resetAccountState: () => set({
    tracks: [],
    lyricsByTrack: {},
    playlists: [],
    queue: [],
    queueIndex: -1,
    view: "library",
    search: "",
    isPlaying: false,
    playbackStatus: "paused",
    sleepTimerEndsAt: null,
    sleepTimerEndTrackId: null,
  }),
}));
