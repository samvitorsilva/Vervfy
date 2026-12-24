"use client";

import { apiFetch } from "@/lib/api/client";

type PlaybackDiagnosticContext = {
  wantsPlayback: boolean;
  attemptActive: boolean;
  crossfadeEnabled: boolean;
  transitionProgress: number;
  transitionActive: boolean;
  standbyTrackPresent: boolean;
  playbackStatus: string;
  queueIndex: number;
};

type DiagnosticElement = {
  paused: boolean;
  muted: boolean;
  volume: number;
  ended: boolean;
  ready_state: number;
  network_state: number;
  current_time: number;
  duration: number | null;
  buffered_ahead: number;
  media_error_code: number | null;
};

const AUDIO_EVENTS = [
  "loadstart",
  "loadedmetadata",
  "canplay",
  "playing",
  "waiting",
  "stalled",
  "play",
  "pause",
  "ended",
  "error",
  "abort",
  "emptied",
  "suspend",
  "seeking",
  "seeked",
] as const;

const MAX_EVENTS_PER_PAGE = 200;

type NetworkInformationLike = {
  type?: string;
  effectiveType?: string;
  downlink?: number;
  rtt?: number;
  saveData?: boolean;
};

function readNetworkInformation(): {
  network_type: string | null;
  network_effective_type: string | null;
  network_downlink_mbps: number | null;
  network_rtt_ms: number | null;
  network_save_data: boolean | null;
} {
  // Network Information is Chromium-only; keep diagnostics useful elsewhere.
  const connection = (navigator as Navigator & {
    connection?: NetworkInformationLike;
  }).connection;
  return {
    network_type: typeof connection?.type === "string" ? connection.type : null,
    network_effective_type: typeof connection?.effectiveType === "string" ? connection.effectiveType : null,
    network_downlink_mbps: typeof connection?.downlink === "number" && Number.isFinite(connection.downlink)
      ? connection.downlink : null,
    network_rtt_ms: typeof connection?.rtt === "number" && Number.isFinite(connection.rtt)
      ? connection.rtt : null,
    network_save_data: typeof connection?.saveData === "boolean" ? connection.saveData : null,
  };
}


export class PlaybackDiagnostics {
  private readonly sessionId = crypto.randomUUID();
  private sequence = 0;
  private sent = 0;
  private disposed = false;
  private readonly listeners: Array<{
    target: EventTarget;
    type: string;
    listener: EventListener;
  }> = [];

  constructor(
    active: HTMLAudioElement,
    standby: HTMLAudioElement,
    private readonly getContext: () => PlaybackDiagnosticContext,
    private readonly getRole: (audio: HTMLAudioElement) => "active" | "standby",
  ) {
    this.attachAudio(active);
    this.attachAudio(standby);
    this.listen(document, "visibilitychange", () => {
      const event = document.visibilityState === "visible" ? "visibility_visible" : "visibility_hidden";
      // Capture both physical elements at the lifecycle boundary. A silent
      // active element can still report paused=false while the standby element
      // is in the middle of a crossfade or handoff.
      this.record(event);
      this.record(event, this.getRole(active), active);
      this.record(event, this.getRole(standby), standby);
    });
    this.listen(window, "pagehide", () => this.record("pagehide"));
    this.listen(window, "pageshow", () => this.record("pageshow"));
    this.listen(window, "online", () => this.record("online"));
    this.listen(window, "offline", () => this.record("offline"));
    this.listen(document, "freeze", () => this.record("freeze"));
    this.listen(document, "resume", () => this.record("resume"));
    this.record("diagnostics_started");
  }

  dispose(): void {
    this.disposed = true;
    for (const item of this.listeners) {
      item.target.removeEventListener(item.type, item.listener);
    }
    this.listeners.length = 0;
  }

  private listen(target: EventTarget, type: string, callback: () => void): void {
    const listener: EventListener = () => callback();
    target.addEventListener(type, listener);
    this.listeners.push({ target, type, listener });
  }

  private attachAudio(audio: HTMLAudioElement): void {
    for (const event of AUDIO_EVENTS) {
      this.listen(audio, event, () => this.record(event, this.getRole(audio), audio));
    }
  }

  mark(event: string, audio: HTMLAudioElement): void {
    this.record(event, this.getRole(audio), audio);
  }

  private snapshot(audio: HTMLAudioElement): DiagnosticElement {
    let bufferedAhead = 0;
    try {
      for (let index = 0; index < audio.buffered.length; index += 1) {
        const start = audio.buffered.start(index);
        const end = audio.buffered.end(index);
        if (audio.currentTime >= start - 0.05 && audio.currentTime <= end) {
          bufferedAhead = Math.max(0, end - audio.currentTime);
          break;
        }
      }
    } catch {
      // Some mobile browsers can invalidate TimeRanges during lifecycle changes.
    }
    return {
      paused: audio.paused,
      muted: audio.muted,
      volume: Math.round(audio.volume * 1000) / 1000,
      ended: audio.ended,
      ready_state: audio.readyState,
      network_state: audio.networkState,
      current_time: Number.isFinite(audio.currentTime) ? audio.currentTime : 0,
      duration: Number.isFinite(audio.duration) ? audio.duration : null,
      buffered_ahead: bufferedAhead,
      media_error_code: audio.error?.code ?? null,
    };
  }

  private record(event: string, role: "active" | "standby" | "page" = "page", audio?: HTMLAudioElement): void {
    if (this.disposed || this.sent >= MAX_EVENTS_PER_PAGE) return;
    this.sent += 1;
    this.sequence += 1;
    let context: PlaybackDiagnosticContext;
    try {
      context = this.getContext();
    } catch {
      return;
    }
    const payload = {
      session_id: this.sessionId,
      sequence: this.sequence,
      event,
      element: role,
      client_time_ms: Date.now(),
      performance_ms: Math.round(performance.now() * 10) / 10,
      visibility: document.visibilityState,
      online: navigator.onLine,
      ...readNetworkInformation(),
      page_lifecycle: document.visibilityState === "hidden" ? "background" : "foreground",
      wants_playback: context.wantsPlayback,
      attempt_active: context.attemptActive,
      crossfade_enabled: context.crossfadeEnabled,
      transition_progress: context.transitionProgress,
      transition_active: context.transitionActive,
      standby_track_present: context.standbyTrackPresent,
      playback_status: context.playbackStatus,
      queue_index: context.queueIndex,
      ...(audio ? this.snapshot(audio) : {}),
      media_session_state: navigator.mediaSession?.playbackState ?? "unsupported",
    };
    void apiFetch(
      "/api/playback/diagnostics",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        keepalive: true,
        cache: "no-store",
      },
      { csrf: true, retryCsrfOnForbidden: false },
    ).catch(() => {
      // Diagnostics must never interrupt or delay playback.
    });
  }
}
