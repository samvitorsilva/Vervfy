"use client";

import { apiFetch, expectOk } from "@/lib/api/client";
import { usePlayerStore, type TrackRecord } from "@/store/player-store";
import { AudioLease } from "@/lib/audio-lease";
import { listenForSessionEnd } from "@/lib/session-events";
import { hasBufferedAudioLead, planAudioTransition, prefetchQueueIndex } from "@/lib/audio-transition";
import { PlaybackDiagnostics } from "@/lib/playback-diagnostics";

interface PlaybackAttempt {
  lease: AudioLease | null;
  trackId: string;
  src: string;
  retrySource: string | null;
  retryCount: number;
  retryTimer: number | null;
  errorTimer?: number | null;
  stallTimer: number | null;
  forceReload: boolean;
  restoreMetadataListener: (() => void) | null;
  requestId: number;
  loading: boolean;
  failed: boolean;
  hasPlayed: boolean;
  wantsPlayback: boolean;
  automaticTransition: boolean;
  retryableNetworkFailure: boolean;
  recovering: boolean;
  recoveryPosition: number | null;
  signedUrlRefreshed: boolean;
  listenedSeconds: number;
  lastListenPosition: number | null;
  listenId: string;
  lastListenSyncSeconds: number;
  listenInFlight: boolean;
  listenRecorded: boolean;
}

const MAX_PLAYBACK_RETRIES = 3;
const PLAYBACK_STALL_TIMEOUT_MS = 5_000;
const PLAYBACK_START_TIMEOUT_MS = 15_000;
const SKIP_DEBOUNCE_MS = 400;

function logAudioFailure(
  context: string,
  audio: HTMLAudioElement,
  error: unknown,
): void {
  const errorName =
    error instanceof Error
      ? error.name
      : error &&
          typeof error === "object" &&
          "name" in error &&
          typeof error.name === "string"
        ? error.name
        : "UnknownError";
  console.warn(`[audio] ${context}`, {
    name: errorName,
    code: audio.error?.code ?? null,
    networkState: audio.networkState,
    readyState: audio.readyState,
  });
}

export interface PlaybackUiCallbacks {
  notify: (message: string) => void;
  listeningUpdated: () => void;
}

export class PlaybackController {
  private audio: HTMLAudioElement;
  private standbyAudio: HTMLAudioElement;
  private standbyLease: AudioLease | null = null;
  private standbyTrackId: string | null = null;
  private standbySourceKey: string | null = null;
  private standbySource: string | null = null;
  private transitionTimer: number | null = null;
  private transitionStarting = false;
  private transitionGeneration = 0;
  private transitionVolume: number | null = null;
  private transitionProgress = 0;
  private standbyTransitionBlocked = false;
  private standbyHasProgressed = false;
  private standbyGaplessStarting = false;
  private standbyLastCurrentTime = 0;
  private standbyRetryTimer: number | null = null;
  private standbyRetryCount = 0;
  private standbyRetryNeeded = false;
  private transitionFailureHandler: ((event: Event) => void) | null = null;
  private transitionFailureAudio: HTMLAudioElement | null = null;
  private transitionPlayingHandler: (() => void) | null = null;
  private crossfadeEnabled = false;
  private attempt: PlaybackAttempt | null = null;
  private startTimer: number | null = null;
  private endTransitionPending = false;
  private handoffAt = Number.NEGATIVE_INFINITY;
  private handoffRetries = 0;
  private automaticFailureSkips = 0;
  private sleepTimerEndsAt: number | null = null;
  private sleepTimer: number | null = null;
  private shufflePlayed = new Set<number>();
  private playlistId: string | null = null;
  private lastPlaybackTime: number;
  private lastMediaPositionUpdateAt = 0;
  private lastStandbyTransitionCheckAt = 0;
  private activeTrack: TrackRecord | null = null;
  private uiCallbacks: PlaybackUiCallbacks | null = null;
  private unsubscribeStore: (() => void) | null = null;
  private unsubscribeSession: (() => void) | null = null;
  private sessionEnded = false;
  private pendingStartPosition: number | null = null;
  private pendingSeekPosition: number | null = null;
  private pendingSeekTrackId: string | null = null;
  private readonly mediaSession: MediaSession | null;
  private readonly audioSession: (EventTarget & { type: string; state?: string }) | null;
  private readonly diagnostics: PlaybackDiagnostics;

  constructor(audio: HTMLAudioElement, standbyAudio: HTMLAudioElement) {
    this.audio = audio;
    this.standbyAudio = standbyAudio;
    this.diagnostics = new PlaybackDiagnostics(
      audio,
      standbyAudio,
      () => ({
        wantsPlayback: this.attempt?.wantsPlayback ?? false,
        attemptActive: this.attempt !== null,
        crossfadeEnabled: this.crossfadeEnabled,
        transitionProgress: this.transitionProgress,
        transitionActive: this.transitionTimer !== null || this.transitionStarting,
        standbyTrackPresent: this.standbyTrackId !== null,
        playbackStatus: usePlayerStore.getState().playbackStatus,
        queueIndex: usePlayerStore.getState().queueIndex,
      }),
      (element) => element === this.audio ? "active" : "standby",
    );
    this.lastPlaybackTime = audio.currentTime;
    this.unsubscribeSession = listenForSessionEnd(() => {
      this.sessionEnded = true;
      this.stop();
      const state = usePlayerStore.getState();
      state.setQueue([], -1);
      state.setTracks([]);
      state.setLibraryMeta([], []);
      state.setSleepTimer(null, null);
      if (this.mediaSession) { this.mediaSession.metadata = null; this.mediaSession.playbackState = "none"; }
    });
    // Tell browsers that support the Audio Session API this page is a music
    // player. This helps the OS keep playback in its media session when the
    // app is backgrounded; browsers without the API continue using HTML audio.
    this.audioSession = (navigator as Navigator & {
      audioSession?: EventTarget & { type: string; state?: string };
    }).audioSession ?? null;
    if (this.audioSession) {
      this.audioSession.type = "playback";
      this.audioSession.addEventListener("statechange", this.onAudioSessionChange);
    }
    this.mediaSession = navigator.mediaSession ?? null;

    this.attachAudioListeners(audio);
    this.standbyAudio.volume = 0;
    this.standbyAudio.preload = "none";
    this.standbyAudio.addEventListener("canplay", this.onStandbyCanPlay);
    this.standbyAudio.addEventListener("playing", this.onStandbyPlaying);
    this.standbyAudio.addEventListener("timeupdate", this.onStandbyTimeUpdate);
    this.standbyAudio.addEventListener("progress", this.onStandbyProgress);
    this.standbyAudio.addEventListener("error", this.onStandbyError);
    this.standbyAudio.addEventListener("stalled", this.onStandbyStalled);
    this.crossfadeEnabled = usePlayerStore.getState().crossfadeEnabled;
    document.addEventListener("visibilitychange", this.onVisibilityChange);
    // Android may restore an installed PWA through the Page Lifecycle API
    // without a fresh visibility transition. Also observe focus/resume and
    // the Audio Session API so playback can recover when audio focus returns.
    document.addEventListener("resume", this.onVisibilityChange);
    window.addEventListener("pageshow", this.onVisibilityChange);
    window.addEventListener("focus", this.onVisibilityChange);
    window.addEventListener("online", this.onOnline);

    this.installMediaSessionActions();
    this.unsubscribeStore = usePlayerStore.subscribe((state) => {
      const activeId = state.queue[state.queueIndex];
      const track = state.tracks.find((item) => item.id === activeId) ?? null;
      if (track !== this.activeTrack) {
        this.activeTrack = track;
        this.updateMediaMetadata();
      }
      if (state.sleepTimerEndsAt !== this.sleepTimerEndsAt) {
        this.sleepTimerEndsAt = state.sleepTimerEndsAt;
        this.scheduleSleepTimer();
      }
      if (state.crossfadeEnabled !== this.crossfadeEnabled) {
        this.crossfadeEnabled = state.crossfadeEnabled;
        if (!state.crossfadeEnabled) {
          this.standbyTransitionBlocked = false;
          if (this.transitionTimer !== null || this.transitionStarting) {
            this.transitionGeneration += 1;
            this.cancelTransition();
            this.audio.volume = this.transitionVolume ?? this.audio.volume;
            this.transitionVolume = null;
            this.standbyAudio.pause();
            this.standbyAudio.currentTime = 0;
            this.standbyAudio.volume = 0;
          }
        }
      }
      if (this.standbyTrackId !== null) {
        const nextIndex = this.nextDeterministicIndex();
        const nextTrack = nextIndex === null ? null : state.tracks.find((item) => item.id === state.queue[nextIndex]) ?? null;
        const nextSourceKey = nextTrack ? `${nextTrack.id}\u0000${nextTrack.offlineUrl || nextTrack.streamUrl}\u0000${nextTrack.leaseUrl || ""}` : null;
        if (!nextTrack || nextTrack.id !== this.standbyTrackId || nextSourceKey !== this.standbySourceKey) this.cancelStandby();
      }
    });
    const state = usePlayerStore.getState();
    this.activeTrack =
      state.tracks.find((item) => item.id === state.queue[state.queueIndex]) ?? null;
    this.sleepTimerEndsAt = state.sleepTimerEndsAt;
    this.updateMediaMetadata();
    this.scheduleSleepTimer();
  }

  private attachAudioListeners(audio: HTMLAudioElement): void {
    audio.addEventListener("timeupdate", this.onTimeUpdate);
    audio.addEventListener("loadedmetadata", this.onMetadata);
    audio.addEventListener("durationchange", this.onMetadata);
    audio.addEventListener("seeked", this.onSeeked);
    audio.addEventListener("playing", this.onPlaying);
    audio.addEventListener("waiting", this.onBuffering);
    audio.addEventListener("stalled", this.onBuffering);
    audio.addEventListener("play", this.onPlay);
    audio.addEventListener("pause", this.onPause);
    audio.addEventListener("ended", this.onEnded);
    audio.addEventListener("error", this.onError);
  }

  private detachAudioListeners(audio: HTMLAudioElement): void {
    audio.removeEventListener("timeupdate", this.onTimeUpdate);
    audio.removeEventListener("loadedmetadata", this.onMetadata);
    audio.removeEventListener("durationchange", this.onMetadata);
    audio.removeEventListener("seeked", this.onSeeked);
    audio.removeEventListener("playing", this.onPlaying);
    audio.removeEventListener("waiting", this.onBuffering);
    audio.removeEventListener("stalled", this.onBuffering);
    audio.removeEventListener("play", this.onPlay);
    audio.removeEventListener("pause", this.onPause);
    audio.removeEventListener("ended", this.onEnded);
    audio.removeEventListener("error", this.onError);
  }

  setUiCallbacks(callbacks: PlaybackUiCallbacks | null): void {
    this.uiCallbacks = callbacks;
  }

  currentTrackId(): string | null {
    const state = usePlayerStore.getState();
    return state.queue[state.queueIndex] ?? null;
  }

  setVolume(volume: number, muted: boolean): void {
    const nextVolume = Math.max(0, Math.min(1, Number.isFinite(volume) ? volume : 0));
    this.audio.muted = muted;
    this.standbyAudio.muted = muted;
    if (this.transitionTimer !== null || this.transitionStarting) {
      this.transitionVolume = nextVolume;
      this.audio.volume = nextVolume * (1 - this.transitionProgress);
      this.standbyAudio.volume = nextVolume * this.transitionProgress;
      return;
    }
    this.audio.volume = nextVolume;
    this.standbyAudio.volume = 0;
  }

  currentPositionSeconds(): number {
    const trackId = this.currentTrackId();
    if (this.attempt?.trackId !== trackId && this.pendingStartPosition !== null) {
      return this.pendingStartPosition;
    }
    return Number.isFinite(this.audio.currentTime) ? Math.max(0, this.audio.currentTime) : 0;
  }

  isPlaying(): boolean {
    return !this.audio.paused;
  }

  seekTo(position: number): void {
    if (!Number.isFinite(position)) return;
    const target = Math.max(0, position);
    if (Number.isFinite(this.audio.duration)) {
      this.pendingSeekPosition = null;
      this.pendingSeekTrackId = null;
      this.audio.currentTime = Math.min(this.audio.duration, target);
      return;
    }
    // Preserve seeks issued before metadata arrives (remote sync, startup,
    // and fast user interaction). Apply them once the active source has a
    // usable duration instead of silently dropping the requested position.
    this.pendingSeekPosition = target;
    this.pendingSeekTrackId = this.currentTrackId();
  }

  applyRemotePlayback(trackId: string, position: number, playing: boolean): void {
    if (!trackId || !Number.isFinite(position)) return;
    const state = usePlayerStore.getState();
    const index = state.queue.indexOf(trackId);
    if (index >= 0) {
      state.setQueueIndex(index);
    } else if (state.tracks.some((track) => track.id === trackId)) {
      const queue = [...state.queue, trackId];
      state.setQueue(queue, queue.length - 1);
    } else {
      return;
    }
    this.pendingStartPosition = Math.max(0, position);
    if (this.currentTrackId() === trackId && this.attempt?.trackId === trackId) {
      this.seekTo(position);
      this.pendingStartPosition = null;
      if (playing && this.audio.paused) this.startTrack(trackId);
      else if (!playing && !this.audio.paused) this.pause();
      return;
    }
    if (!playing) {
      this.audio.pause();
      state.setPlaying(false);
      state.setPlaybackStatus("paused");
      return;
    }
    this.startTrack(trackId);
  }

  setPlaylistContext(playlistId: string | null): void {
    this.playlistId = playlistId;
  }

  setInitialShuffleHistory(index: number): void {
    this.shufflePlayed = new Set([index]);
  }

  clearShuffleHistory(): void {
    this.shufflePlayed.clear();
  }

  startTrack(
    trackId: string,
    debounceSkip = false,
    automaticTransition = false,
  ): void {
    if (this.sessionEnded) return;
    if (this.attempt && this.attempt.trackId !== trackId) this.cancelStandby();
    if (this.startTimer !== null) {
      window.clearTimeout(this.startTimer);
      this.startTimer = null;
    }

    if (debounceSkip) {
      this.cancelAttempt();
      this.audio.pause();
      this.audio.removeAttribute("src");
      this.audio.load();
      this.startTimer = window.setTimeout(() => {
        this.startTimer = null;
        this.beginTrack(trackId, automaticTransition);
      }, SKIP_DEBOUNCE_MS);
      return;
    }
    this.beginTrack(trackId, automaticTransition);
  }

  playQueueIndex(
    index: number,
    debounceSkip = false,
    automaticTransition = false,
  ): void {
    const trackId = usePlayerStore.getState().queue[index];
    if (!trackId) return;
    if (!automaticTransition) this.cancelStandby();
    usePlayerStore.getState().setQueueIndex(index);
    this.startTrack(trackId, debounceSkip, automaticTransition);
  }

  playNext(automatic: boolean, skipFailedTrack = false): void {
    const state = usePlayerStore.getState();
    if (!state.queue.length) return;

    if (automatic && state.repeat === "one" && !skipFailedTrack) {
      this.seekTo(0);
      if (this.attempt) {
        this.attempt.wantsPlayback = true;
        this.attempt.failed = false;
        this.attempt.recovering = false;
        this.attempt.recoveryPosition = null;
      }
      void this.audio.play().catch((error: unknown) => {
        if (this.attempt) {
          this.handlePlaybackFailure(
            this.attempt,
            error,
            "The track could not restart. Please try again.",
          );
        } else {
          this.notify("The track could not restart. Please try again.");
        }
      });
      return;
    }

    let nextIndex = state.queueIndex + 1;
    if (state.shuffle) {
      this.shufflePlayed.add(state.queueIndex);
      let choices = state.queue
        .map((_, index) => index)
        .filter((index) => index !== state.queueIndex);
      if (automatic && state.repeat === "off") {
        choices = choices.filter((index) => !this.shufflePlayed.has(index));
        if (!choices.length) {
          this.pauseAtQueueEnd();
          return;
        }
      } else if (
        automatic &&
        state.repeat === "all" &&
        !choices.some((index) => !this.shufflePlayed.has(index))
      ) {
        this.shufflePlayed = new Set([state.queueIndex]);
      }
      if (!choices.length) choices = [state.queueIndex];
      nextIndex = choices[Math.floor(Math.random() * choices.length)];
      this.shufflePlayed.add(nextIndex);
    } else if (nextIndex >= state.queue.length) {
      // Match prior library behavior: wrap the queue even when repeat is off.
      // Shuffle + repeat-off still stops after every track has played once.
      nextIndex = 0;
    }
    this.playQueueIndex(nextIndex, !automatic, automatic);
  }

  playPrevious(): void {
    const state = usePlayerStore.getState();
    if (!state.queue.length) return;
    if (this.audio.currentTime > 3) {
      this.seekTo(0);
      return;
    }
    this.playQueueIndex(Math.max(0, state.queueIndex - 1), true);
  }

  togglePlayback(trackId: string | null): void {
    if (!trackId) return;
    if (!this.audio.paused) {
      this.pause();
      return;
    }
    this.startTrack(trackId);
  }

  pause(): void {
    this.cancelTransition();
    this.standbyAudio.pause();
    this.audio.volume = this.transitionVolume ?? this.audio.volume;
    this.transitionVolume = null;
    this.standbyAudio.volume = 0;
    this.standbyGaplessStarting = false;
    if (this.standbyTrackId) this.standbyAudio.currentTime = 0;
    this.standbyTransitionBlocked = false;
    if (this.attempt) {
      this.attempt.wantsPlayback = false;
      this.attempt.recovering = false;
      this.attempt.requestId += 1;
      this.clearAttemptTimers(this.attempt);
    }
    this.audio.pause();
    const state = usePlayerStore.getState();
    state.setPlaying(false);
    state.setPlaybackStatus("paused");
  }

  stop(): void {
    this.cancelStandby();
    if (this.startTimer !== null) window.clearTimeout(this.startTimer);
    this.startTimer = null;
    this.cancelAttempt();
    this.audio.pause();
    this.audio.removeAttribute("src");
    this.audio.load();
    const state = usePlayerStore.getState();
    state.setPlaying(false);
    state.setPlaybackStatus("paused");
  }

  dispose(): void {
    this.diagnostics.dispose();
    this.unsubscribeSession?.();
    this.unsubscribeSession = null;
    this.stop();
    if (this.startTimer !== null) window.clearTimeout(this.startTimer);
    this.startTimer = null;
    if (this.sleepTimer !== null) window.clearTimeout(this.sleepTimer);
    this.sleepTimer = null;
    this.cancelAttempt();
    this.detachAudioListeners(this.audio);
    this.standbyAudio.removeEventListener("canplay", this.onStandbyCanPlay);
    this.standbyAudio.removeEventListener("playing", this.onStandbyPlaying);
    this.standbyAudio.removeEventListener("timeupdate", this.onStandbyTimeUpdate);
    this.standbyAudio.removeEventListener("progress", this.onStandbyProgress);
    this.standbyAudio.removeEventListener("error", this.onStandbyError);
    this.standbyAudio.removeEventListener("stalled", this.onStandbyStalled);
    document.removeEventListener("visibilitychange", this.onVisibilityChange);
    document.removeEventListener("resume", this.onVisibilityChange);
    window.removeEventListener("pageshow", this.onVisibilityChange);
    window.removeEventListener("focus", this.onVisibilityChange);
    window.removeEventListener("online", this.onOnline);
    this.audioSession?.removeEventListener("statechange", this.onAudioSessionChange);
    this.unsubscribeStore?.();
    this.unsubscribeStore = null;
    for (const action of this.mediaActions) {
      try {
        this.mediaSession?.setActionHandler(action, null);
      } catch {
        // Unsupported actions are ignored by the browser.
      }
    }
  }

  private readonly mediaActions: MediaSessionAction[] = [
    "play",
    "pause",
    "previoustrack",
    "nexttrack",
    "seekbackward",
    "seekforward",
    "seekto",
  ];

  private installMediaSessionActions(): void {
    if (!this.mediaSession) return;
    const actions: Array<[MediaSessionAction, MediaSessionActionHandler]> = [
      ["play", () => this.togglePlayback(this.currentTrackId())],
      ["pause", () => this.pause()],
      ["previoustrack", () => this.playPrevious()],
      ["nexttrack", () => this.playNext(false)],
      ["seekbackward", (details) =>
        this.seek(-(Number(details.seekOffset) || 10))],
      ["seekforward", (details) =>
        this.seek(Number(details.seekOffset) || 10)],
      ["seekto", (details) => {
        if (Number.isFinite(details.seekTime)) this.seekTo(details.seekTime ?? 0);
      }],
    ];
    for (const [action, handler] of actions) {
      try {
        this.mediaSession.setActionHandler(action, handler);
      } catch {
        // Unsupported actions are ignored by the browser.
      }
    }
  }

  private updateMediaMetadata(): void {
    if (!this.mediaSession) return;
    const track = this.activeTrack;
    if (!track) {
      this.mediaSession.metadata = null;
      this.mediaSession.playbackState = "none";
      return;
    }
    this.mediaSession.playbackState = this.audio.paused ? "paused" : "playing";
    if (!("MediaMetadata" in window)) return;
    try {
      this.mediaSession.metadata = new MediaMetadata({
        title: track.title || "Unknown title",
        artist: track.artist || "Unknown artist",
        album: track.album || "",
        artwork: [96, 128, 192, 256, 384, 512].map((size) => ({
          src: new URL(track.coverUrl, window.location.href).href,
          sizes: `${size}x${size}`,
          type: "image/jpeg",
        })),
      });
    } catch (error) {
      console.warn("Could not set system media metadata", error);
    }
  }

  private updateMediaPosition(force = false): void {
    const now = performance.now();
    if (!force && now - this.lastMediaPositionUpdateAt < 1_000) return;
    if (
      !this.mediaSession?.setPositionState ||
      !Number.isFinite(this.audio.duration) ||
      this.audio.duration <= 0 ||
      !Number.isFinite(this.audio.currentTime)
    ) {
      return;
    }
    try {
      this.mediaSession.setPositionState({
        duration: this.audio.duration,
        position: Math.max(0, Math.min(this.audio.currentTime, this.audio.duration)),
        playbackRate: this.audio.playbackRate || 1,
      });
      this.lastMediaPositionUpdateAt = now;
    } catch {
      // Browsers may reject position updates before media metadata is ready.
    }
  }

  private seek(offset: number): void {
    if (!Number.isFinite(offset)) return;
    const currentTime = Number.isFinite(this.audio.currentTime) ? this.audio.currentTime : 0;
    this.seekTo(currentTime + offset);
  }

  private notify(message: string): void {
    if (this.uiCallbacks) this.uiCallbacks.notify(message);
    else console.warn(`[audio] ${message}`);
  }

  private async recordListen(attempt: PlaybackAttempt): Promise<void> {
    if (attempt.listenInFlight) return;
    attempt.listenInFlight = true;
    const listenedSeconds = Math.round(attempt.listenedSeconds * 10) / 10;
    let saved = false;
    try {
      await expectOk(
        await apiFetch(
          "/api/library/listening",
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              trackId: attempt.trackId,
              listenId: attempt.listenId,
              listenedSeconds,
            }),
          },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      attempt.listenRecorded = true;
      attempt.lastListenSyncSeconds = listenedSeconds;
      saved = true;
      this.uiCallbacks?.listeningUpdated();
    } catch (error) {
      // Keep the checkpoint pending. The next timeupdate, pause or end retries
      // with the same id, so a lost response cannot create a duplicate play.
      console.error("Could not save listening history.", error);
    } finally {
      attempt.listenInFlight = false;
    }
    if (saved && attempt.listenedSeconds > listenedSeconds + 0.05) {
      void this.recordListen(attempt);
    }

    const playlistId = this.playlistId;
    if (!playlistId) return;
    this.playlistId = null;
    try {
      const response = await expectOk(
        await apiFetch(
          `/api/library/playlists/${encodeURIComponent(playlistId)}/listening`,
          { method: "POST" },
          { csrf: true, retryCsrfOnForbidden: true },
        ),
      );
      const result: unknown = await response.json();
      if (
        !result ||
        typeof result !== "object" ||
        !("playlistId" in result) ||
        result.playlistId !== playlistId ||
        !("lastPlayedAt" in result) ||
        typeof result.lastPlayedAt !== "number" ||
        !Number.isFinite(result.lastPlayedAt)
      ) {
        throw new Error("The server returned invalid playlist listening data.");
      }
      const state = usePlayerStore.getState();
      state.setPlaylists(
        state.playlists.map((playlist) =>
          playlist.id === playlistId
            ? { ...playlist, lastPlayedAt: result.lastPlayedAt as number }
            : playlist,
        ),
      );
    } catch (error) {
      console.error("Could not save playlist listening history.", error);
    }
  }

  private readonly onTimeUpdate = (): void => {
    const currentTime = this.audio.currentTime;
    const madeProgress = currentTime > this.lastPlaybackTime + 0.05;
    this.lastPlaybackTime = currentTime;
    this.updateMediaPosition();
    const now = performance.now();
    if (now - this.lastStandbyTransitionCheckAt >= 100) {
      this.lastStandbyTransitionCheckAt = now;
      this.updateStandbyTransition();
    }
    if (!madeProgress) return;

    this.endTransitionPending = false;
    const attempt = this.attempt;
    if (attempt?.wantsPlayback && !this.audio.paused) {
      const listenDelta =
        attempt.lastListenPosition === null
          ? 0
          : currentTime - attempt.lastListenPosition;
      if (listenDelta > 0 && listenDelta <= 5) {
        attempt.listenedSeconds += listenDelta;
      }
      attempt.lastListenPosition = currentTime;
      const listenThreshold =
        this.audio.duration > 0 ? Math.min(30, this.audio.duration / 2) : 30;
      if (
        attempt.listenedSeconds >= listenThreshold &&
        (!attempt.listenRecorded ||
          attempt.listenedSeconds - attempt.lastListenSyncSeconds >= 15)
      ) {
        void this.recordListen(attempt);
      }
    }
    this.clearStallTimer(attempt);
    if (attempt?.wantsPlayback && !this.audio.paused) {
      this.armProgressWatchdog(attempt);
    }
    if (
      attempt?.wantsPlayback &&
      !this.audio.paused &&
      this.audio.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA
    ) {
      const state = usePlayerStore.getState();
      if (state.playbackStatus !== "playing") state.setPlaybackStatus("playing");
    }
  };

  private readonly onMetadata = (): void => {
    const pendingSeek = this.pendingSeekPosition;
    if (
      pendingSeek !== null &&
      this.pendingSeekTrackId === this.currentTrackId() &&
      Number.isFinite(this.audio.duration)
    ) {
      this.pendingSeekPosition = null;
      this.pendingSeekTrackId = null;
      this.audio.currentTime = Math.min(this.audio.duration, pendingSeek);
    }
    this.lastPlaybackTime = this.audio.currentTime;
    this.updateMediaPosition(true);
  };

  private readonly onSeeked = (): void => {
    this.attempt?.lease?.warm();
    this.lastPlaybackTime = this.audio.currentTime;
    if (this.attempt) this.attempt.lastListenPosition = this.audio.currentTime;
    this.updateMediaPosition(true);
  };

  private readonly onPlaying = (): void => {
    const attempt = this.attempt;
    if (attempt) {
      attempt.hasPlayed = true;
      attempt.retryableNetworkFailure = false;
      attempt.lastListenPosition = this.audio.currentTime;
      attempt.recovering = false;
      attempt.retryCount = 0;
      attempt.signedUrlRefreshed = false;
      attempt.retrySource = this.audio.currentSrc || attempt.retrySource;
    }
    this.automaticFailureSkips = 0;
    this.clearStallTimer(attempt);
    if (attempt?.wantsPlayback && !this.audio.paused) {
      this.armProgressWatchdog(attempt);
    }
    const state = usePlayerStore.getState();
    state.setPlaying(true);
    state.setPlaybackStatus("playing");
    if (this.mediaSession) this.mediaSession.playbackState = "playing";
  };

  private readonly onBuffering = (): void => {
    const attempt = this.attempt;
    if (!attempt?.wantsPlayback || this.audio.paused) return;
    usePlayerStore.getState().setPlaybackStatus("buffering");
    // Android installed PWAs may throttle timers while the screen is locked.
    // Do not turn a background buffering event into a terminal playback failure.
    if (document.visibilityState === "hidden") return;
    this.armProgressWatchdog(
      attempt,
      attempt.hasPlayed ? PLAYBACK_STALL_TIMEOUT_MS : PLAYBACK_START_TIMEOUT_MS,
    );
  };

  private armProgressWatchdog(
    attempt: PlaybackAttempt,
    timeoutMs = PLAYBACK_STALL_TIMEOUT_MS * 2,
  ): void {
    this.clearStallTimer(attempt);
    if (
      this.attempt !== attempt ||
      !attempt.wantsPlayback ||
      this.audio.paused ||
      this.audio.ended ||
      document.visibilityState !== "visible"
    ) return;

    const position = this.audio.currentTime;
    attempt.stallTimer = window.setTimeout(() => {
      attempt.stallTimer = null;
      if (this.attempt !== attempt || !attempt.wantsPlayback || this.audio.paused || this.audio.ended) return;
      if (document.visibilityState !== "visible") return;
      if (this.audio.currentTime > position + 0.1) {
        this.armProgressWatchdog(attempt);
        return;
      }
      this.handlePlaybackFailure(
        attempt,
        new Error("Playback made no progress while the media element was playing"),
        "Playback stopped unexpectedly. Check your connection and try again.",
        "stalled",
      );
    }, timeoutMs);
  }

  private readonly onPlay = (): void => {
    const state = usePlayerStore.getState();
    state.setPlaying(true);
    state.setPlaybackStatus("buffering");
    if (this.mediaSession) this.mediaSession.playbackState = "playing";
  };

  private readonly onPause = (): void => {
    // Browsers dispatch pause immediately before ended for naturally completed
    // media. Let onEnded own queue advancement and standby promotion; otherwise
    // this handler tears down a valid background crossfade before handoff.
    if (this.audio.ended) return;
    const attempt = this.attempt;
    if (
      attempt?.recovering ||
      (attempt?.wantsPlayback &&
        this.audio.error !== null &&
        this.audio.error !== undefined)
    ) {
      return;
    }
    if (
      attempt?.wantsPlayback &&
      !this.audio.ended &&
      document.visibilityState === "visible"
    ) {
      // A native pause that wasn't requested by the user (or by a recovery
      // reload) must not clear wantsPlayback. Treat it as a stalled stream so
      // the normal bounded retry path can reload the source and resume.
      this.handlePlaybackFailure(
        attempt,
        new Error("Audio playback was interrupted unexpectedly"),
        "Playback stopped unexpectedly. Check your connection and try again.",
        "stalled",
      );
      return;
    }
    if (
      document.visibilityState === "hidden" &&
      attempt?.wantsPlayback &&
      !this.audio.ended
    ) {
      usePlayerStore.getState().setPlaybackStatus("buffering");
      this.retryAfterHandoff(attempt);
      return;
    }
    this.clearStallTimer(attempt);
    if (this.transitionTimer !== null) {
      this.cancelTransition();
      this.audio.volume = this.transitionVolume ?? this.audio.volume;
      this.transitionVolume = null;
      this.standbyAudio.pause();
      this.standbyAudio.volume = 0;
    }
    if (attempt) {
      const threshold =
        this.audio.duration > 0 ? Math.min(30, this.audio.duration / 2) : 30;
      if (attempt.listenedSeconds >= threshold) void this.recordListen(attempt);
      attempt.wantsPlayback = false;
      attempt.lastListenPosition = null;
    }
    const state = usePlayerStore.getState();
    state.setPlaying(false);
    state.setPlaybackStatus(attempt?.failed ? "failed" : "paused");
    if (this.mediaSession) this.mediaSession.playbackState = "paused";
  };

  // Android can pause the promoted element just after a background handoff.
  // Retry at most twice, only within 10 s of it, so that later pauses
  // (phone call, another app) are left alone.
  private retryAfterHandoff(attempt: PlaybackAttempt): void {
    if (performance.now() - this.handoffAt > 10_000 || this.handoffRetries >= 2) return;
    this.handoffRetries += 1;
    window.setTimeout(() => {
      if (this.attempt !== attempt || !attempt.wantsPlayback || !this.audio.paused || this.audio.ended) return;
      void this.audio.play().catch(() => {});
    }, this.handoffRetries * 500);
  }

  private readonly onEnded = (): void => {
    const attempt = this.attempt;
    const threshold =
      this.audio.duration > 0 ? Math.min(30, this.audio.duration / 2) : 30;
    if (attempt && attempt.listenedSeconds >= threshold) {
      void this.recordListen(attempt);
    }
    if (this.endTransitionPending) return;
    this.endTransitionPending = true;
    const state = usePlayerStore.getState();
    if (
      state.sleepTimerEndTrackId &&
      state.sleepTimerEndTrackId === state.queue[state.queueIndex]
    ) {
      // The standby element may already be audible during a crossfade. Stop
      // both elements before clearing the end-of-track sleep timer.
      this.cancelStandby();
      this.audio.pause();
      state.setSleepTimer(null, null);
      state.setPlaying(false);
      state.setPlaybackStatus("paused");
      return;
    }
    if (this.handoffStandby()) return;
    if (this.crossfadeEnabled && this.standbyTrackId !== null) {
      console.warn("[audio] handoff failed", {
        blocked: this.standbyTransitionBlocked,
        readyState: this.standbyAudio.readyState,
        paused: this.standbyAudio.paused,
      });
    }
    this.playNext(true);
  };

  private readonly onAudioSessionChange = (): void => {
    // Do not fight an active OS interruption (for example, a phone call).
    // When Android restores audio focus, resume only if the user still wants
    // playback; restorePlayback enforces that intent and preserves position.
    if (this.audioSession?.state === "interrupted") return;
    if (this.audioSession?.state === "active" || document.visibilityState === "visible") {
      this.restorePlayback();
    }
  };

  private readonly onVisibilityChange = (): void => {
    const attempt = this.attempt;
    if (document.visibilityState !== "visible") {
      // Clear watchdogs before the OS suspends JavaScript timers. Native audio
      // can continue buffering independently while the PWA is backgrounded.
      this.clearStallTimer(attempt);
      return;
    }
    attempt?.lease?.warm();
    this.restorePlayback();
    if (
      attempt &&
      this.attempt === attempt &&
      attempt.wantsPlayback &&
      !attempt.failed &&
      !this.audio.paused &&
      this.audio.readyState < HTMLMediaElement.HAVE_FUTURE_DATA
    ) {
      this.onBuffering();
    }
  };

  private readonly onOnline = (): void => {
    const attempt = this.attempt;
    attempt?.lease?.warm();
    if (attempt) {
      const threshold =
        this.audio.duration > 0 ? Math.min(30, this.audio.duration / 2) : 30;
      if (
        attempt.listenedSeconds >= threshold &&
        (!attempt.listenRecorded ||
          attempt.listenedSeconds - attempt.lastListenSyncSeconds >= 15)
      ) {
        void this.recordListen(attempt);
      }
    }
    if (this.standbyTrackId && (this.standbyRetryNeeded || this.standbyAudio.error || this.standbySource === null)) {
      this.scheduleStandbyRetry(this.standbyTrackId, this.transitionGeneration);
    }
    if (!attempt?.failed || !attempt.retryableNetworkFailure) return;
    this.restoreFailedNetworkAttempt(attempt);
  };

  private readonly onError = (): void => {
    const attempt = this.attempt;
    if (
      !attempt ||
      attempt.failed ||
      (this.audio.src !== attempt.src && this.audio.src !== attempt.retrySource) ||
      (attempt.recovering &&
        this.audio.error?.code === MediaError.MEDIA_ERR_ABORTED)
    ) {
      return;
    }
    const error = new Error("Audio element emitted a media error");
    error.name =
      this.audio.error?.code === MediaError.MEDIA_ERR_NETWORK
        ? "NetworkError"
        : this.audio.error?.code === MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED
          ? "NotSupportedError"
          : "MediaError";
    logAudioFailure("audio error event", this.audio, error);
    if (attempt.errorTimer !== null && attempt.errorTimer !== undefined) return;
    // The service worker reports B2's HTTP status through a message. Give that
    // message a short window to arrive before using the media element's generic
    // network/decode error.
    attempt.errorTimer = window.setTimeout(() => {
      attempt.errorTimer = null;
      if (this.attempt !== attempt || attempt.failed) return;
      this.handlePlaybackFailure(
        attempt,
        error,
        "This track could not be played. Check the file format or your connection.",
      );
    }, 250);
  };

  private nextDeterministicIndex(): number | null {
    const state = usePlayerStore.getState();
    return prefetchQueueIndex(state.queue, state.queueIndex, state.shuffle, state.repeat, state.sleepTimerEndTrackId);
  }

  private hasBufferedLead(audio: HTMLAudioElement, requiredSeconds: number): boolean {
    const ranges = Array.from({ length: audio.buffered.length }, (_, index) => ({
      start: audio.buffered.start(index),
      end: audio.buffered.end(index),
    }));
    return hasBufferedAudioLead(audio.currentTime, ranges, requiredSeconds);
  }

  private updateStandbyTransition(): void {
    const state = usePlayerStore.getState();
    const index = this.nextDeterministicIndex();
    if (index === null || !Number.isFinite(this.audio.duration)) { this.cancelStandby(); return; }
    const trackId = state.queue[index];
    if (!trackId || trackId === state.queue[state.queueIndex]) { this.cancelStandby(); return; }
    const track = state.tracks.find((item) => item.id === trackId);
    if (!track) { this.cancelStandby(); return; }
    const sourceKey = `${track.id}\u0000${track.offlineUrl || track.streamUrl}\u0000${track.leaseUrl || ""}`;
    const remaining = this.audio.duration - this.audio.currentTime;
    const plan = planAudioTransition(this.audio.duration, state.crossfadeEnabled, state.crossfadeSeconds);
    const fade = plan.crossfadeSeconds;
    // Some mobile media pipelines stop sending ended when the final buffered
    // fragment arrives after a stall. A final timeupdate at the duration must
    // still hand off the queue instead of leaving the current title frozen.
    if (remaining <= 0.05) {
      this.onEnded();
      return;
    }
    if (remaining > plan.prefetchLeadSeconds) {
      if (this.standbyTrackId !== null) this.cancelStandby();
      return;
    }
    if (this.standbyTrackId !== trackId || this.standbySourceKey !== sourceKey) {
      this.cancelStandby();
      const generation = ++this.transitionGeneration;
      const lease = !track.offlineUrl && track.leaseUrl ? new AudioLease(track.leaseUrl) : null;
      this.standbyLease = lease;
      this.standbyTrackId = trackId;
      this.standbySourceKey = sourceKey;
      this.standbyTransitionBlocked = false;
      this.standbyRetryCount = 0;
      this.standbyRetryNeeded = false;
      this.standbyHasProgressed = false;
      this.standbyGaplessStarting = false;
      this.standbyLastCurrentTime = 0;
      const setStandbySource = (url: string) => {
        if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId) return;
        this.standbySource = url;
        // Select full preload before assigning the source. Upgrading from
        // metadata to auto later calls load() again and can abort the active
        // Range request on slower mobile connections.
        this.standbyAudio.preload = "auto";
        this.standbyAudio.src = url;
        this.standbyAudio.load();
      };
      if (lease) {
        void lease.source().then(setStandbySource).catch(() => {
          if (generation === this.transitionGeneration) this.scheduleStandbyRetry(trackId, generation);
        });
      } else {
        setStandbySource(new URL(track.offlineUrl || track.streamUrl, window.location.href).href);
      }
    }
    if (
      this.standbyTrackId === trackId &&
      this.standbySource &&
      this.standbyAudio.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA &&
      // One second of verified audio is enough to re-arm after a mobile stall.
      // The fade clock follows incoming media time and pauses safely on stalls.
      this.hasBufferedLead(this.standbyAudio, 1) &&
      !this.standbyTransitionBlocked &&
      fade > 0 &&
      remaining <= fade &&
      !this.audio.paused &&
      this.transitionTimer === null &&
      !this.transitionStarting
    ) {
      this.beginCrossfade(index, trackId, fade);
    }
    // With crossfade disabled, start the already-buffered standby element just
    // before the boundary. This moves the autoplay decision ahead of the
    // background track change; it remains inaudible until it is promoted.
    if (
      fade === 0 &&
      this.standbyTrackId === trackId &&
      this.standbySource &&
      remaining <= 0.75 &&
      this.standbyAudio.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA &&
      this.hasBufferedLead(this.standbyAudio, 1) &&
      !this.standbyTransitionBlocked &&
      this.standbyAudio.paused &&
      !this.standbyGaplessStarting &&
      !this.audio.paused
    ) {
      const generation = this.transitionGeneration;
      this.standbyGaplessStarting = true;
      this.standbyAudio.muted = this.audio.muted;
      this.standbyAudio.volume = 0;
      void this.standbyAudio.play().then(() => {
        this.standbyGaplessStarting = false;
        if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId) {
          this.standbyAudio.pause();
        }
      }).catch(() => {
        this.standbyGaplessStarting = false;
        if (generation === this.transitionGeneration && this.standbyTrackId === trackId) {
          this.standbyTransitionBlocked = true;
        }
      });
    }
  }

  private beginCrossfade(index: number, trackId: string, seconds: number): void {
    if (this.standbyTrackId !== trackId) return;
    const generation = ++this.transitionGeneration;
    const outgoing = this.audio;
    const incoming = this.standbyAudio;
    // Metadata preload is enough to identify the standby track, but not enough
    // to crossfade it. Keep the outgoing audio steady until incoming data is
    // buffered so the volume ramp cannot outrun playback readiness.
    incoming.preload = "auto";
    this.transitionVolume = outgoing.volume;
    this.transitionProgress = 0;
    incoming.muted = outgoing.muted;
    // The standby element may be resuming after a temporary buffer stall.
    // Preserve its media position so recovery never restarts the next track.
    incoming.volume = 0;
    this.transitionStarting = true;
    let incomingHasPlayed = false;
    const markIncomingPlaying = () => { incomingHasPlayed = true; };
    this.transitionPlayingHandler = markIncomingPlaying;
    incoming.addEventListener("playing", markIncomingPlaying);
    const handleStandbyFailure = (event: Event) => {
      if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId) return;
      // Browsers can emit waiting while the incoming element is still starting.
      // Only treat a post-start buffer interruption as a failed overlap.
      if (event.type !== "error" && !incomingHasPlayed && !incoming.error) return;
      this.standbyTransitionBlocked = true;
      this.cancelTransition();
      outgoing.volume = this.transitionVolume ?? outgoing.volume;
      this.transitionVolume = null;
      incoming.volume = 0;
      // Let the browser resume a temporarily stalled stream when it has data
      // again. An actual media error invalidates the source and its lease.
      if (event.type === "error" || incoming.error) {
        this.scheduleStandbyRetry(trackId, generation);
      }
    };
    this.transitionFailureHandler = handleStandbyFailure;
    this.transitionFailureAudio = incoming;
    incoming.addEventListener("waiting", handleStandbyFailure);
    incoming.addEventListener("error", handleStandbyFailure);
    void incoming.play().then(() => {
      if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId || !this.transitionStarting) { incoming.pause(); return; }
      this.transitionStarting = false;
      // Drive the fade from incoming media time, not wall-clock timer ticks.
      // If the next track buffers during the overlap, its currentTime stops and
      // the outgoing track must remain audible until the incoming track resumes.
      const fadeStartTime = incoming.currentTime;
      let lastIncomingTime = incoming.currentTime;
      let lastIncomingProgressAt = performance.now();
      this.transitionTimer = window.setInterval(() => {
        if (
          generation !== this.transitionGeneration ||
          this.standbyTrackId !== trackId ||
          incoming.ended
        ) {
          this.cancelTransition();
          incoming.pause();
          outgoing.volume = this.transitionVolume ?? outgoing.volume;
          this.transitionVolume = null;
          return;
        }
        const now = performance.now();
        if (incoming.currentTime > lastIncomingTime + 0.02) {
          lastIncomingTime = incoming.currentTime;
          lastIncomingProgressAt = now;
        } else if (incomingHasPlayed && incoming.paused) {
          // A browser/OS pause after successful standby playback must terminate
          // the overlap. Otherwise the fade timer remains alive with frozen
          // media time and the outgoing track can be left attenuated until end.
          handleStandbyFailure(new Event("pause"));
          return;
        } else if (incomingHasPlayed && now - lastIncomingProgressAt > 1_500) {
          // Some engines fail to dispatch waiting/stalled reliably. Never let
          // the outgoing track remain attenuated while incoming time is frozen.
          handleStandbyFailure(new Event("stalled"));
          return;
        }
        const elapsed = Math.max(0, incoming.currentTime - fadeStartTime);
        const progress = Math.min(1, elapsed / seconds);
        this.transitionProgress = progress;
        const baseVolume = this.transitionVolume ?? 1;
        outgoing.volume = baseVolume * (1 - progress);
        incoming.volume = baseVolume * progress;
        if (progress >= 1) {
          // Do not hand over at the exact end of the buffered overlap. Keep
          // the outgoing element alive until the incoming stream has a little
          // verified runway beyond the fade.
          if (!this.hasBufferedLead(incoming, 1)) {
            this.transitionProgress = 0.92;
            outgoing.volume = baseVolume * 0.08;
            incoming.volume = baseVolume * 0.92;
            return;
          }
          this.promoteStandby(index, trackId);
        }
      }, 50);
    }).catch((error: unknown) => {
      if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId) return;
      this.cancelTransition();
      // play() can reject before the fade interval starts. Clear the saved
      // volume here as well, otherwise a later user volume change can be
      // overwritten by stale transition state.
      outgoing.volume = this.transitionVolume ?? outgoing.volume;
      this.transitionVolume = null;
      incoming.pause();
      incoming.volume = 0;
      this.standbyTransitionBlocked = true;
      const errorName =
        error && typeof error === "object" && "name" in error && typeof error.name === "string"
          ? error.name
          : "";
      // A transient media/network rejection must refresh the standby lease and
      // source. NotAllowedError is a browser playback-policy decision, not a
      // stream failure, so leave it blocked rather than retrying it repeatedly.
      if (errorName !== "NotAllowedError") {
        this.standbyRetryNeeded = true;
        this.scheduleStandbyRetry(trackId, generation);
      }
    });
  }

  private handoffStandby(): boolean {
    const state = usePlayerStore.getState();
    const index = this.nextDeterministicIndex();
    // Background pages may have throttled JavaScript timers, but an already
    // playing standby element can still carry audio through the track boundary.
    // Keep it even if it is briefly buffering: restarting the track on the other
    // element while hidden can be refused or suspended by mobile browsers.
    if (
      index === null ||
      this.standbyTrackId !== state.queue[index] ||
      !this.standbySource ||
      this.standbyAudio.error ||
      (!this.standbyHasProgressed && this.standbyAudio.currentTime <= 0.05) ||
      this.standbyAudio.paused ||
      this.standbyAudio.ended
    ) return false;
    this.promoteStandby(index, this.standbyTrackId);
    return true;
  }

  private promoteStandby(index: number, trackId: string): void {
    if (this.standbyTrackId !== trackId) return;
    this.cancelTransition();
    const outgoing = this.audio;
    const incoming = this.standbyAudio;
    this.cancelAttempt();
    // Detach the active-track pause handler before intentionally stopping the
    // outgoing element. Otherwise its pause event can be mistaken for an
    // unexpected interruption and launch a redundant recovery attempt.
    this.detachAudioListeners(outgoing);
    outgoing.pause();
    const normalVolume = this.transitionVolume ?? outgoing.volume;
    incoming.muted = outgoing.muted;
    incoming.volume = normalVolume;
    outgoing.volume = normalVolume;
    this.transitionVolume = null;
    this.transitionProgress = 0;
    // The standby-specific readiness listener must follow the element role
    // when the two audio elements are swapped.
    incoming.removeEventListener("canplay", this.onStandbyCanPlay);
    incoming.removeEventListener("playing", this.onStandbyPlaying);
    incoming.removeEventListener("timeupdate", this.onStandbyTimeUpdate);
    incoming.removeEventListener("progress", this.onStandbyProgress);
    outgoing.addEventListener("canplay", this.onStandbyCanPlay);
    outgoing.addEventListener("playing", this.onStandbyPlaying);
    outgoing.addEventListener("timeupdate", this.onStandbyTimeUpdate);
    outgoing.addEventListener("progress", this.onStandbyProgress);
    this.standbyHasProgressed = false;
    this.standbyLastCurrentTime = outgoing.currentTime;
    this.audio = incoming;
    this.standbyAudio = outgoing;
    this.diagnostics.mark("handoff_promoted", incoming);
    this.handoffAt = performance.now();
    this.handoffRetries = 0;
    this.attachAudioListeners(incoming);
    const state = usePlayerStore.getState();
    state.setAudioElement(incoming);
    this.beginTrack(trackId, true);
    state.setQueueIndex(index);
    if (this.attempt) {
      this.attempt.listenedSeconds = Math.max(0, this.audio.currentTime);
      this.attempt.lastListenPosition = this.audio.currentTime;
    }
  }

  private cancelTransition(): void {
    if (this.transitionTimer !== null) window.clearInterval(this.transitionTimer);
    this.transitionTimer = null;
    this.transitionStarting = false;
    this.transitionProgress = 0;
    const failureAudio = this.transitionFailureAudio;
    if (this.transitionPlayingHandler && failureAudio) {
      failureAudio.removeEventListener("playing", this.transitionPlayingHandler);
      this.transitionPlayingHandler = null;
    }
    if (this.transitionFailureHandler && failureAudio) {
      failureAudio.removeEventListener("waiting", this.transitionFailureHandler);
      failureAudio.removeEventListener("error", this.transitionFailureHandler);
      this.transitionFailureHandler = null;
      this.transitionFailureAudio = null;
    }
  }

  private readonly onStandbyCanPlay = (): void => {
    this.standbyTransitionBlocked = false;
    this.standbyRetryCount = 0;
    this.standbyRetryNeeded = false;
    if (this.standbyRetryTimer !== null) window.clearTimeout(this.standbyRetryTimer);
    this.standbyRetryTimer = null;
    this.updateStandbyTransition();
  };

  private readonly onStandbyPlaying = (): void => {
    this.standbyTransitionBlocked = false;
    this.standbyRetryNeeded = false;
  };

  private readonly onStandbyTimeUpdate = (): void => {
    const currentTime = this.standbyAudio.currentTime;
    if (currentTime > this.standbyLastCurrentTime + 0.02) {
      this.standbyHasProgressed = true;
      this.standbyLastCurrentTime = currentTime;
    }
  };

  private readonly onStandbyProgress = (): void => {
    if (
      this.standbyAudio.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA &&
      this.hasBufferedLead(this.standbyAudio, 1)
    ) {
      this.standbyTransitionBlocked = false;
      this.standbyRetryNeeded = false;
      // Re-arm immediately on recovery rather than waiting for another outgoing
      // timeupdate, which mobile browsers may throttle during a network stall.
      this.updateStandbyTransition();
    }
  };

  private readonly onStandbyError = (): void => {
    if (this.standbyTrackId === null || this.standbySource === null) return;
    // A failed Range or preload request can leave an audio element permanently
    // errored. Refresh the authorized lease and reload this same standby track.
    this.standbyTransitionBlocked = true;
    this.standbyRetryNeeded = true;
    this.scheduleStandbyRetry(this.standbyTrackId, this.transitionGeneration);
  };

  private readonly onStandbyStalled = (): void => {
    if (this.standbyTrackId === null || this.standbySource === null) return;
    const state = usePlayerStore.getState();
    const plan = planAudioTransition(this.audio.duration, state.crossfadeEnabled, state.crossfadeSeconds);
    const requiredLead = plan.crossfadeSeconds > 0 ? plan.crossfadeSeconds + 1 : 1;
    if (this.hasBufferedLead(this.standbyAudio, requiredLead)) return;
    // A stalled event is advisory, not proof that the stream has failed.
    // On slow mobile links, reloading here aborts the in-flight Range request;
    // repeated stalls can then create an abort/reload loop before any audio buffers.
    // Keep this source alive and let progress/canplay/playing unblock the transition.
    this.standbyTransitionBlocked = true;
  };

  private scheduleStandbyRetry(trackId: string, generation: number): void {
    if (this.standbyRetryTimer !== null || !this.standbySourceKey) return;
    const delay = Math.min(8_000, 750 * 2 ** Math.min(this.standbyRetryCount, 4));
    this.standbyRetryCount += 1;
    this.standbyRetryTimer = window.setTimeout(() => {
      this.standbyRetryTimer = null;
      if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId) return;
      if (!navigator.onLine) return;
      const lease = this.standbyLease;
      if (lease) lease.invalidate();
      const reload = (url: string) => {
        if (generation !== this.transitionGeneration || this.standbyTrackId !== trackId) return;
        this.standbySource = url;
        this.standbyRetryNeeded = false;
        this.standbyAudio.pause();
        this.standbyAudio.removeAttribute("src");
        this.standbyAudio.preload = "auto";
        this.standbyAudio.src = url;
        this.standbyAudio.load();
      };
      if (lease) void lease.source().then(reload).catch(() => this.scheduleStandbyRetry(trackId, generation));
      else if (this.standbySource) reload(this.standbySource);
    }, delay);
  }

  private cancelStandby(): void {
    this.standbyGaplessStarting = false;
    // updateStandbyTransition can call this repeatedly when prefetch is not
    // available (for example, while shuffle is enabled). Do not repeatedly
    // reset an already-empty media element: load() emits abort/emptied events
    // and can churn Android's background media pipeline.
    const hasStandbyState =
      this.standbyTrackId !== null ||
      this.standbySourceKey !== null ||
      this.standbySource !== null ||
      this.standbyLease !== null ||
      this.transitionTimer !== null ||
      this.transitionStarting ||
      this.standbyAudio.getAttribute("src") !== null ||
      !this.standbyAudio.paused;
    if (!hasStandbyState) return;

    const wasTransitioning = this.transitionTimer !== null || this.transitionStarting;
    if (this.standbyRetryTimer !== null) window.clearTimeout(this.standbyRetryTimer);
    this.standbyRetryTimer = null;
    this.standbyRetryCount = 0;
    this.standbyRetryNeeded = false;
    this.cancelTransition();
    if (wasTransitioning) {
      this.audio.volume = this.transitionVolume ?? this.audio.volume;
      this.transitionVolume = null;
      this.standbyAudio.pause();
    }
    this.transitionGeneration += 1;
    this.standbyLease?.dispose();
    this.standbyLease = null;
    this.standbyTrackId = null;
    this.standbySourceKey = null;
    this.standbySource = null;
    this.standbyTransitionBlocked = false;
    this.standbyHasProgressed = false;
    this.standbyLastCurrentTime = 0;
    this.standbyAudio.pause();
    this.standbyAudio.removeAttribute("src");
    this.standbyAudio.load();
    this.standbyAudio.volume = 0;
    this.standbyAudio.preload = "none";
  }

  private restorePlayback(): void {
    if (this.checkSleepTimer()) return;
    if (this.audio.ended) {
      this.onEnded();
      return;
    }
    const attempt = this.attempt;
    if (attempt?.failed && attempt.retryableNetworkFailure) {
      this.restoreFailedNetworkAttempt(attempt);
      return;
    }
    if (
      attempt?.wantsPlayback &&
      !attempt.failed &&
      this.audio.paused &&
      attempt.retryTimer === null
    ) {
      this.runPlaybackAttempt(attempt);
    }
  }

  private restoreFailedNetworkAttempt(attempt: PlaybackAttempt): void {
    attempt.failed = false;
    attempt.wantsPlayback = true;
    attempt.retryCount = 0;
    attempt.retryableNetworkFailure = false;
    attempt.recoveryPosition = Number.isFinite(this.audio.currentTime)
      ? this.audio.currentTime
      : null;
    this.runPlaybackAttempt(attempt);
  }

  private beginTrack(trackId: string, automaticTransition: boolean): void {
    if (this.sessionEnded) return;
    const state = usePlayerStore.getState();
    const track = state.tracks.find((item) => item.id === trackId);
    if (!track) return;
    if (this.pendingSeekTrackId !== null && this.pendingSeekTrackId !== trackId) {
      this.pendingSeekPosition = null;
      this.pendingSeekTrackId = null;
    }
    if (!automaticTransition) this.automaticFailureSkips = 0;

    const src = new URL(
      track.offlineUrl || track.streamUrl,
      window.location.href,
    ).href;
    const currentAttempt = this.attempt;
    if (currentAttempt?.src === src && !currentAttempt.failed && this.audio.paused) {
      currentAttempt.wantsPlayback = true;
      currentAttempt.recoveryPosition = this.audio.currentTime;
      this.runPlaybackAttempt(currentAttempt);
      return;
    }
    if (
      currentAttempt?.src === src &&
      !currentAttempt.failed &&
      currentAttempt.wantsPlayback &&
      (currentAttempt.loading || !this.audio.paused)
    ) {
      return;
    }

    this.cancelAttempt();
    const useStandby = this.standbyTrackId === trackId;
    const preparedLease = useStandby ? this.standbyLease : null;
    const preparedSource = useStandby ? this.standbySource : null;
    const attempt: PlaybackAttempt = {
      lease: preparedLease ?? (!track.offlineUrl && track.leaseUrl ? new AudioLease(track.leaseUrl) : null),
      trackId,
      src,
      retrySource: preparedSource,
      retryCount: 0,
      retryTimer: null,
      stallTimer: null,
      forceReload: false,
      restoreMetadataListener: null,
      requestId: 0,
      loading: false,
      failed: false,
      hasPlayed: false,
      wantsPlayback: true,
      automaticTransition,
      retryableNetworkFailure: false,
      recovering: false,
      recoveryPosition: null,
      signedUrlRefreshed: false,
      listenedSeconds: 0,
      lastListenPosition: null,
      listenId: crypto.randomUUID().replaceAll("-", ""),
      lastListenSyncSeconds: 0,
      listenInFlight: false,
      listenRecorded: false,
    };
    if (this.pendingStartPosition !== null) {
      attempt.recoveryPosition = this.pendingStartPosition;
      this.pendingStartPosition = null;
    }
    this.attempt = attempt;
    if (useStandby) {
      this.standbyLease = null;
      this.standbyTrackId = null;
      this.standbySourceKey = null;
      this.standbySource = null;
      this.standbyAudio.volume = 0;
      this.standbyAudio.removeAttribute("src");
      this.standbyAudio.load();
      this.standbyAudio.preload = "none";
    }
    this.runPlaybackAttempt(attempt);
  }

  private runPlaybackAttempt(attempt: PlaybackAttempt): void {
    if (this.attempt !== attempt) return;
    const requestId = ++attempt.requestId;
    attempt.loading = true;
    if (attempt.lease) {
      void attempt.lease.source().then((source) => {
        if (this.attempt !== attempt || attempt.requestId !== requestId || !attempt.wantsPlayback) return;
        attempt.retrySource = source;
        this.playResolvedAttempt(attempt, source, requestId);
      }).catch((error: unknown) => {
        if (this.attempt !== attempt || attempt.requestId !== requestId) return;
        this.handlePlaybackFailure(attempt, { name: "NetworkError" }, "Playback authorization is unavailable.");
        void error; // Never log capabilities, response bodies or network error URLs.
      });
      return;
    }
    this.playResolvedAttempt(attempt, attempt.retrySource ?? attempt.src, requestId);
  }

  private playResolvedAttempt(attempt: PlaybackAttempt, source: string, requestId: number): void {
    const needsLoad =
      this.audio.src !== source ||
      this.audio.error !== null ||
      this.audio.networkState === HTMLMediaElement.NETWORK_NO_SOURCE ||
      attempt.forceReload;
    if (needsLoad) {
      attempt.recovering = true;
      if (this.audio.src !== source || attempt.forceReload) {
        this.audio.pause();
        this.audio.removeAttribute("src");
        this.audio.load();
      }
      this.audio.src = source;
      this.audio.load();
      attempt.forceReload = false;
    }
    const state = usePlayerStore.getState();
    state.setPlaying(true);
    state.setPlaybackStatus("buffering");

    const startPlayback = () => {
      attempt.restoreMetadataListener = null;
      if (
        this.attempt !== attempt ||
        attempt.requestId !== requestId ||
        !attempt.wantsPlayback
      ) {
        return;
      }
      if (attempt.recoveryPosition !== null && attempt.recoveryPosition > 0) {
        const duration = this.audio.duration;
        this.audio.currentTime =
          Number.isFinite(duration) && duration > 0
            ? Math.min(attempt.recoveryPosition, duration)
            : attempt.recoveryPosition;
      }
      attempt.recoveryPosition = null;
      void this.audio.play().then(
        () => {
          if (this.attempt === attempt && attempt.requestId === requestId) {
            attempt.loading = false;
          }
        },
        (error: unknown) => {
          if (
            this.attempt !== attempt ||
            attempt.requestId !== requestId
          ) {
            return;
          }
          attempt.loading = false;
          if (
            error &&
            typeof error === "object" &&
            "name" in error &&
            error.name === "AbortError" &&
            !attempt.wantsPlayback
          ) {
            return;
          }
          logAudioFailure("play() rejected", this.audio, error);
          this.handlePlaybackFailure(
            attempt,
            error,
            "The track could not start. Please try again.",
          );
        },
      );
    };

    if (
      attempt.recoveryPosition !== null &&
      attempt.recoveryPosition > 0 &&
      this.audio.readyState < HTMLMediaElement.HAVE_METADATA
    ) {
      const onMetadata = () => {
        if (attempt.restoreMetadataListener === onMetadata) {
          attempt.restoreMetadataListener = null;
        }
        startPlayback();
      };
      attempt.restoreMetadataListener = onMetadata;
      this.audio.addEventListener("loadedmetadata", onMetadata, { once: true });
      return;
    }
    startPlayback();
  }

  private handlePlaybackFailure(
    attempt: PlaybackAttempt,
    error: unknown,
    message: string,
    failureKind: "media" | "stalled" = "media",
  ): void {
    if (
      this.attempt !== attempt ||
      attempt.failed ||
      attempt.retryTimer !== null ||
      !attempt.wantsPlayback
    ) {
      return;
    }
    attempt.loading = false;
    const errorName =
      error && typeof error === "object" && "name" in error && typeof error.name === "string"
        ? error.name
        : "";
    // Mobile browsers may reject a background play() call while the app is
    // suspended. Keep the automatic track start pending so visibilitychange
    // can retry it when the app returns, instead of marking playback failed.
    if (errorName === "NotAllowedError" && document.visibilityState === "hidden") {
      attempt.recovering = false;
      attempt.recoveryPosition = Number.isFinite(this.audio.currentTime)
        ? this.audio.currentTime
        : null;
      usePlayerStore.getState().setPlaybackStatus("buffering");
      return;
    }
    const mediaErrorCode = this.audio.error?.code;
    const retryableNetworkError =
      (failureKind === "stalled" ||
        errorName === "NetworkError" ||
        mediaErrorCode === MediaError.MEDIA_ERR_ABORTED ||
        mediaErrorCode === MediaError.MEDIA_ERR_NETWORK);
    const unsupportedMediaError =
      errorName === "NotSupportedError" ||
      mediaErrorCode === MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED;
    // Unsupported media may be a stale signed URL once; after that, stop retrying.
    const retryable =
      retryableNetworkError ||
      (unsupportedMediaError && !attempt.signedUrlRefreshed);

    if (!retryable || attempt.retryCount >= MAX_PLAYBACK_RETRIES) {
      attempt.failed = true;
      attempt.wantsPlayback = false;
      attempt.retryableNetworkFailure = retryableNetworkError;
      attempt.recovering = false;
      this.clearAttemptTimers(attempt);
      this.audio.pause();
      const state = usePlayerStore.getState();
      state.setPlaying(false);
      state.setPlaybackStatus("failed");
      this.notify(errorName === "NotAllowedError" ? "Press play to start." : message);
      if (
        attempt.automaticTransition &&
        this.automaticFailureSkips < state.queue.length - 1
      ) {
        this.automaticFailureSkips += 1;
        this.playNext(true, true);
      }
      return;
    }

    if (attempt.restoreMetadataListener) {
      this.audio.removeEventListener("loadedmetadata", attempt.restoreMetadataListener);
      attempt.restoreMetadataListener = null;
    }
    attempt.recoveryPosition = Number.isFinite(this.audio.currentTime)
      ? this.audio.currentTime
      : null;
    attempt.recovering = true;
    // A stalled media resource may remain stuck even when play() resolves.
    // Force a fresh request on retry while preserving the current position.
    attempt.forceReload = failureKind === "stalled";
    const reusableSignedSource =
      [this.audio.currentSrc, attempt.retrySource].find(
        (candidate) => candidate && candidate !== attempt.src,
      ) ?? null;
    // A media error can be the first visible symptom of an expired or
    // rejected signed URL. Do not spend the first recovery attempt replaying
    // the same capability merely because the browser still exposes currentSrc.
    const refreshSignedUrl = Boolean(attempt.lease) && !attempt.signedUrlRefreshed;
    if (refreshSignedUrl) {
      attempt.signedUrlRefreshed = true;
      attempt.lease?.invalidate();
    }
    attempt.retrySource = refreshSignedUrl ? null : reusableSignedSource;
    attempt.retryCount += 1;
    usePlayerStore.getState().setPlaybackStatus("buffering");
    logAudioFailure("retrying playback", this.audio, error);

    const delay = Math.min(500 * 2 ** (attempt.retryCount - 1), 4_000);
    attempt.retryTimer = window.setTimeout(() => {
      attempt.retryTimer = null;
      if (this.attempt !== attempt || !attempt.wantsPlayback) return;
      this.audio.pause();
      this.runPlaybackAttempt(attempt);
    }, delay);
  }

  private pauseAtQueueEnd(): void {
    this.audio.pause();
    const state = usePlayerStore.getState();
    state.setPlaying(false);
    state.setPlaybackStatus("paused");
  }

  private scheduleSleepTimer(): void {
    if (this.sleepTimer !== null) window.clearTimeout(this.sleepTimer);
    this.sleepTimer = null;
    if (this.sleepTimerEndsAt === null) return;
    const delay = Math.max(0, this.sleepTimerEndsAt - Date.now());
    this.sleepTimer = window.setTimeout(() => {
      this.sleepTimer = null;
      this.checkSleepTimer();
    }, delay);
  }

  private checkSleepTimer(): boolean {
    const endsAt = this.sleepTimerEndsAt;
    if (endsAt === null || endsAt > Date.now()) return false;
    const state = usePlayerStore.getState();
    if (state.sleepTimerEndsAt !== endsAt) return false;
    this.sleepTimerEndsAt = null;
    // A crossfade can have two active media elements. Cancelling standby first
    // restores the outgoing volume and prevents the incoming track escaping
    // the sleep timer.
    this.cancelStandby();
    this.audio.pause();
    state.setSleepTimer(null, null);
    state.setPlaying(false);
    state.setPlaybackStatus("paused");
    return true;
  }

  private cancelAttempt(): void {
    const attempt = this.attempt;
    if (!attempt) return;
    attempt.lease?.dispose();
    attempt.wantsPlayback = false;
    attempt.recovering = false;
    attempt.requestId += 1;
    this.clearAttemptTimers(attempt);
    if (attempt.restoreMetadataListener) {
      this.audio.removeEventListener("loadedmetadata", attempt.restoreMetadataListener);
      attempt.restoreMetadataListener = null;
    }
    this.attempt = null;
  }

  private clearAttemptTimers(attempt: PlaybackAttempt): void {
    if (attempt.errorTimer !== null && attempt.errorTimer !== undefined) {
      window.clearTimeout(attempt.errorTimer);
      attempt.errorTimer = null;
    }
    if (attempt.retryTimer !== null) {
      window.clearTimeout(attempt.retryTimer);
      attempt.retryTimer = null;
    }
    this.clearStallTimer(attempt);
  }

  private clearStallTimer(attempt: PlaybackAttempt | null): void {
    if (attempt?.stallTimer !== null && attempt?.stallTimer !== undefined) {
      window.clearTimeout(attempt.stallTimer);
      attempt.stallTimer = null;
    }
  }
}

let activeController: PlaybackController | null = null;

export function installPlaybackController(audio: HTMLAudioElement, standbyAudio: HTMLAudioElement): () => void {
  activeController?.dispose();
  const controller = new PlaybackController(audio, standbyAudio);
  activeController = controller;
  return () => {
    if (activeController === controller) activeController = null;
    controller.dispose();
  };
}

export function getPlaybackController(): PlaybackController | null {
  return activeController;
}
