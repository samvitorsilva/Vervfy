"use client";

import { ApiError, apiFetch, expectOk } from "@/lib/api/client";
import { listenForSessionEnd } from "@/lib/session-events";
import { getPlaybackController } from "@/lib/playback-controller";
import { usePlayerStore, type RepeatMode } from "@/store/player-store";
import { useSyncExternalStore } from "react";

export type ConnectDevice = {
  device_id: string;
  device_type: "phone" | "tablet" | "computer";
  connected: boolean;
  active: boolean;
};
export type ConnectState = {
  enabled: boolean;
  status: "disabled" | "connecting" | "connected" | "reconnecting";
  deviceId: string | null;
  devices: ConnectDevice[];
  ownerDeviceId: string | null;
  revision: number;
  playing: boolean;
  positionSeconds: number;
  trackId: string | null;
  repeat: RepeatMode;
  ticketStatus: "not_requested" | "requesting" | "issued" | "error";
  ticketHttpStatus: number | null;
  helloReceived: boolean;
  claimStatus: "not_sent" | "pending" | "accepted" | "rejected" | "unconfirmed";
  lastError: string | null;
};

const SUBPROTOCOL = "vervfy.connect.v1";
const EMPTY: ConnectState = {
  enabled: false,
  status: "disabled",
  deviceId: null,
  devices: [],
  ownerDeviceId: null,
  revision: 0,
  playing: false,
  positionSeconds: 0,
  trackId: null,
  repeat: "off",
  ticketStatus: "not_requested",
  ticketHttpStatus: null,
  helloReceived: false,
  claimStatus: "not_sent",
  lastError: null,
};

let sharedState: ConnectState = EMPTY;
const sharedListeners = new Set<() => void>();
let activeClient: ConnectClient | null = null;

function subscribeSharedState(listener: () => void): () => void {
  sharedListeners.add(listener);
  return () => sharedListeners.delete(listener);
}

function getSharedState(): ConnectState {
  return sharedState;
}

export function useConnectState(): ConnectState {
  return useSyncExternalStore(subscribeSharedState, getSharedState, getSharedState);
}

export function setActiveConnectClient(client: ConnectClient | null): void {
  activeClient = client;
}

export function sendActiveConnectCommand(
  action: "play" | "pause" | "next" | "previous" | "seek" | "repeat",
  target: string,
  positionSeconds?: number,
  repeat?: RepeatMode,
): void {
  activeClient?.sendCommand(action, target, positionSeconds, repeat);
}

function deviceType(): ConnectDevice["device_type"] {
  const ua = navigator.userAgent;
  if (/iPad|Tablet|PlayBook|Silk/i.test(ua) || (navigator.maxTouchPoints > 1 && /Macintosh/i.test(ua))) return "tablet";
  if (/Mobi|Android/i.test(ua)) return "phone";
  return "computer";
}

// Each tab owns a separate socket lease. Keep the identity across component
// remounts, but never share it with another tab through localStorage.
let tabDeviceId: string | null = null;
function deviceId(): string {
  return tabDeviceId ??= crypto.randomUUID().replaceAll("-", "");
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

export class ConnectClient {
  private state: ConnectState = { ...EMPTY };
  private listeners = new Set<(state: ConnectState) => void>();
  private socket: WebSocket | null = null;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private syncTimer: ReturnType<typeof setInterval> | null = null;
  private retryCount = 0;
  private revision = 0;
  private owner: string | null = null;
  private id: string | null = null;
  private stopped = true;
  private generation = 0;
  private claimPending = false;
  private lastSyncAt = 0;
  private lastMessageAt = 0;
  private lastSnapshotKey = "";
  private cleanupSession: (() => void) | null = null;
  private unsubscribePlayback: (() => void) | null = null;

  subscribe(listener: (state: ConnectState) => void): () => void {
    this.listeners.add(listener);
    listener(this.state);
    return () => this.listeners.delete(listener);
  }

  private publish(patch: Partial<ConnectState>): void {
    this.state = { ...this.state, ...patch };
    sharedState = this.state;
    for (const listener of sharedListeners) listener();
    for (const listener of this.listeners) listener(this.state);
  }

  async start(): Promise<void> {
    if (!this.stopped) return;
    this.stopped = false;
    const generation = ++this.generation;
    this.cleanupSession = listenForSessionEnd(() => this.stop());
    try {
      const response = await expectOk(await apiFetch("/api/connect/config", { cache: "no-store" }));
      const config: unknown = await response.json();
      if (this.stopped || generation !== this.generation) return;
      if (!isRecord(config)) {
        this.finishStartup({ ...EMPTY, lastError: "config_invalid" });
        return;
      }
      if (config.enabled !== true || typeof config.websocket_url !== "string") {
        this.finishStartup({ ...EMPTY, lastError: config.enabled === false ? "connect_disabled" : "config_invalid" });
        return;
      }
      const url = new URL(config.websocket_url);
      if (url.protocol !== "wss:" && !(url.protocol === "ws:" && ["localhost", "127.0.0.1"].includes(url.hostname))) {
        throw new Error("Invalid Connect socket URL");
      }
      this.id = deviceId();
      this.publish({ ...EMPTY, enabled: true, status: "connecting", deviceId: this.id });
      this.unsubscribePlayback = usePlayerStore.subscribe((state, previousState) => {
        const trackId = state.queue[state.queueIndex] ?? null;
        const previousTrackId = previousState.queue[previousState.queueIndex] ?? null;
        if (
          state.isPlaying !== previousState.isPlaying ||
          trackId !== previousTrackId ||
          state.repeat !== previousState.repeat
        ) {
          this.syncPlayback(true);
        }
      });
      this.syncTimer = setInterval(() => {
        // Recover half-open sockets and missing claim/state acknowledgements.
        // Server heartbeats arrive every 20 seconds.
        if (this.socket && (Date.now() - this.lastMessageAt > 45_000 ||
          (this.claimPending && Date.now() - this.lastSyncAt > 15_000))) {
          this.socket.close(4000, "Connect response timeout");
          return;
        }
        this.syncPlayback();
      }, 4000);
      this.connect(url.href);
    } catch (error) {
      if (this.stopped || generation !== this.generation) return;
      this.publish({
        ...EMPTY,
        lastError: error instanceof ApiError ? `config_http_${error.status}` : "config_network_error",
      });
      if (!(error instanceof ApiError) || error.status === 429 || error.status >= 500) {
        this.retryCount += 1;
        this.publish({ status: "reconnecting" });
        const delay = Math.min(30_000, 1000 * 2 ** Math.min(this.retryCount - 1, 5));
        this.retryTimer = setTimeout(() => {
          this.retryTimer = null;
          this.cleanupSession?.();
          this.cleanupSession = null;
          this.stopped = true;
          void this.start();
        }, delay);
      } else {
        this.finishStartup({
          ...EMPTY,
          lastError: error instanceof ApiError ? `config_http_${error.status}` : "config_network_error",
        });
      }
    }
  }

  private finishStartup(state: ConnectState): void {
    this.stopped = true;
    this.cleanupSession?.();
    this.cleanupSession = null;
    this.publish(state);
  }

  private async connect(url: string): Promise<void> {
    if (this.stopped || !this.id) return;
    const generation = this.generation;
    this.publish({
      status: this.retryCount ? "reconnecting" : "connecting",
      ticketStatus: "requesting",
      ticketHttpStatus: null,
      helloReceived: false,
    });
    try {
      const response = await expectOk(await apiFetch("/api/connect/ticket", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device_id: this.id, device_type: deviceType() }),
      }, { csrf: true, retryCsrfOnForbidden: true }));
      if (this.stopped || generation !== this.generation) return;
      this.publish({ ticketStatus: "issued", ticketHttpStatus: response.status });
      const data: unknown = await response.json();
      if (!isRecord(data) || typeof data.ticket !== "string" || data.ticket.length > 128) throw new Error("Invalid Connect ticket");
      if (this.stopped || generation !== this.generation) return;
      const socket = new WebSocket(url, [SUBPROTOCOL, data.ticket]);
      this.socket = socket;
      this.lastMessageAt = Date.now();
      socket.onopen = () => {
        if (this.socket !== socket) return;
      };
      socket.onmessage = (event) => {
        if (this.socket === socket) this.onMessage(event.data);
      };
      socket.onerror = () => {
        if (this.socket !== socket) return;
        this.publish({ lastError: "websocket_error" });
        socket.close();
      };
      socket.onclose = (event) => {
        if (this.socket !== socket) return;
        this.socket = null;
        this.claimPending = false;
        if (!this.stopped) {
          this.publish({
            claimStatus: this.state.claimStatus === "pending" ? "unconfirmed" : this.state.claimStatus,
            lastError: `websocket_close_${event.code}`,
          });
          this.scheduleReconnect(url);
        }
      };
    } catch (error) {
      if (this.stopped || generation !== this.generation) return;
      this.publish({
        ticketStatus: "error",
        ticketHttpStatus: error instanceof ApiError ? error.status : null,
        lastError: error instanceof ApiError ? `ticket_http_${error.status}` : "ticket_network_error",
      });
      if (error instanceof ApiError && error.status === 401) {
        this.stop();
        return;
      }
      if (!this.stopped) this.scheduleReconnect(url);
    }
  }

  private scheduleReconnect(url: string): void {
    if (this.retryTimer !== null || this.stopped) return;
    this.retryCount += 1;
    this.publish({ status: "reconnecting" });
    const delay = Math.min(30_000, 500 * 2 ** Math.min(this.retryCount, 6));
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      void this.connect(url);
    }, delay * (0.8 + Math.random() * 0.4));
  }

  private onMessage(raw: unknown): void {
    if (typeof raw !== "string" || raw.length > 4096) {
      this.socket?.close(1009);
      return;
    }
    let value: unknown;
    try { value = JSON.parse(raw); } catch { this.socket?.close(1008); return; }
    if (!isRecord(value) || typeof value.type !== "string") return;
    this.lastMessageAt = Date.now();
    if (value.type === "ping") {
      this.send({ type: "pong" });
      return;
    }
    if (value.type === "hello") {
      this.retryCount = 0;
      this.publish({ status: "connected", lastError: null });
      this.owner = typeof value.owner_device_id === "string" ? value.owner_device_id : null;
      const state = isRecord(value.state) ? value.state : null;
      if (state && typeof state.revision === "number") this.revision = state.revision;
      const devices = Array.isArray(value.devices) ? value.devices.filter((item): item is ConnectDevice =>
        isRecord(item) && typeof item.device_id === "string" &&
        ["phone", "tablet", "computer"].includes(String(item.device_type)) && typeof item.connected === "boolean" && typeof item.active === "boolean"
      ) : [];
      this.publish({
        deviceId: this.id,
        devices,
        ownerDeviceId: this.owner,
        revision: this.revision,
        trackId: state && typeof state.track_id === "string" ? state.track_id : null,
        playing: state?.playing === true,
        positionSeconds: state && typeof state.position_seconds === "number" ? state.position_seconds : 0,
        repeat: state && ["off", "all", "one"].includes(String(state.repeat)) ? state.repeat as RepeatMode : "off",
        helloReceived: true,
      });
      if (this.owner === this.id && state && (state.repeat === "off" || state.repeat === "all" || state.repeat === "one")) {
        usePlayerStore.getState().setRepeat(state.repeat);
      }
      if (this.owner && this.owner !== this.id) getPlaybackController()?.pause();
      this.syncPlayback(true);
      return;
    }
    if (value.type === "devices" && Array.isArray(value.devices)) {
      const devices = value.devices.filter((item): item is ConnectDevice =>
        isRecord(item) && typeof item.device_id === "string" && ["phone", "tablet", "computer"].includes(String(item.device_type))
          && typeof item.connected === "boolean" && typeof item.active === "boolean"
      );
      this.publish({ devices });
      return;
    }
    if (value.type === "claim_ack" || value.type === "state_ack") {
      if (typeof value.revision === "number") {
        this.revision = Math.max(this.revision, value.revision);
        this.publish({ revision: this.revision });
      }
      this.claimPending = false;
      this.publish({
        claimStatus: value.type === "claim_ack" || this.owner === this.id ? "accepted" : this.state.claimStatus,
        lastError: null,
      });
      if (value.type === "state_ack" || this.owner === this.id) this.syncPlayback();
      return;
    }
    if (value.type === "error") {
      this.claimPending = false;
      this.publish({
        claimStatus: this.state.claimStatus === "pending" ? "rejected" : this.state.claimStatus,
        lastError: typeof value.code === "string" ? value.code : "server_error",
      });
      if (value.code === "stale_state") void this.refreshState();
      return;
    }
    if (value.type === "owner" && typeof value.owner_device_id === "string") {
      const previousOwner = this.owner;
      this.owner = value.owner_device_id;
      const state = isRecord(value.state) ? value.state : null;
      if (state && typeof state.revision === "number") this.revision = state.revision;
      const confirmedSelfOwnership = this.owner === this.id;
      if (confirmedSelfOwnership) this.claimPending = false;
      this.publish({
        ownerDeviceId: this.owner,
        revision: this.revision,
        trackId: state && typeof state.track_id === "string" ? state.track_id : null,
        playing: state?.playing === true,
        positionSeconds: state && typeof state.position_seconds === "number" ? state.position_seconds : 0,
        repeat: state && ["off", "all", "one"].includes(String(state.repeat)) ? state.repeat as RepeatMode : "off",
        ...(confirmedSelfOwnership ? { claimStatus: "accepted" as const, lastError: null } : {}),
      });
      if (this.owner === this.id && state && (state.repeat === "off" || state.repeat === "all" || state.repeat === "one")) {
        usePlayerStore.getState().setRepeat(state.repeat);
      }
      if (this.owner !== this.id) getPlaybackController()?.pause();
      else if (previousOwner !== this.id && state && typeof state.track_id === "string") {
        getPlaybackController()?.applyRemotePlayback(state.track_id, Number(state.position_seconds) || 0, state.playing === true);
      }
      if (confirmedSelfOwnership) this.syncPlayback();
      return;
    }
    if (value.type === "snapshot" && value.owner_device_id === this.owner && isRecord(value.state)) {
      const state = value.state;
      if (typeof state.revision !== "number" || state.revision < this.revision) return;
      if (typeof state.revision === "number") this.revision = state.revision;
      this.publish({
        revision: this.revision,
        trackId: typeof state.track_id === "string" ? state.track_id : null,
        playing: state.playing === true,
        positionSeconds: typeof state.position_seconds === "number" ? state.position_seconds : this.state.positionSeconds,
        repeat: ["off", "all", "one"].includes(String(state.repeat)) ? state.repeat as RepeatMode : this.state.repeat,
      });
      return;
    }
    if (value.type === "command" && value.target_device_id === this.id) this.applyCommand(value);
  }

  private applyCommand(value: Record<string, unknown>): void {
    if (value.action === "repeat") {
      if (value.repeat === "off" || value.repeat === "all" || value.repeat === "one") {
        usePlayerStore.getState().setRepeat(value.repeat);
      }
      return;
    }
    const controller = getPlaybackController();
    if (!controller) return;
    switch (value.action) {
      case "play":
        if (!controller.isPlaying()) controller.togglePlayback(controller.currentTrackId());
        break;
      case "pause": controller.pause(); break;
      case "next": controller.playNext(false); break;
      case "previous": controller.playPrevious(); break;
      case "seek": controller.seekTo(Number(value.position_seconds)); break;
    }
  }

  private async refreshState(): Promise<void> {
    const generation = this.generation;
    const revision = this.revision;
    try {
      const response = await expectOk(await apiFetch("/api/connect/state", { cache: "no-store" }));
      const value: unknown = await response.json();
      if (this.stopped || generation !== this.generation || revision !== this.revision || !isRecord(value)) return;
      this.owner = typeof value.owner_device_id === "string" ? value.owner_device_id : null;
      const state = isRecord(value.state) ? value.state : null;
      if (state && typeof state.revision === "number") this.revision = state.revision;
      this.publish({
        ownerDeviceId: this.owner,
        revision: this.revision,
        trackId: state && typeof state.track_id === "string" ? state.track_id : null,
        playing: state?.playing === true,
        positionSeconds: state && typeof state.position_seconds === "number" ? state.position_seconds : 0,
        repeat: state && ["off", "all", "one"].includes(String(state.repeat)) ? state.repeat as RepeatMode : "off",
      });
      if (this.owner && this.owner !== this.id) getPlaybackController()?.pause();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) this.stop();
    }
  }

  private send(message: Record<string, unknown>): boolean {
    if (this.socket?.readyState !== WebSocket.OPEN) return false;
    const packed = JSON.stringify(message);
    if (packed.length > 4096) return false;
    this.socket.send(packed);
    return true;
  }

  private syncPlayback(force = false): void {
    if (!this.state.enabled || !this.state.helloReceived || this.socket?.readyState !== WebSocket.OPEN || this.claimPending) return;
    const controller = getPlaybackController();
    const trackId = controller?.currentTrackId();
    if (!controller || !trackId) return;
    const playing = controller.isPlaying();
    const position = controller.currentPositionSeconds();
    const repeat = usePlayerStore.getState().repeat;
    const key = `${trackId}:${playing}:${repeat}:${Math.floor(position / 4)}`;
    if (!force && key === this.lastSnapshotKey && Date.now() - this.lastSyncAt < 4000) return;
    if (!playing && this.owner !== this.id) return;
    const revision = this.revision + 1;
    if (playing && (this.owner !== this.id || this.state.trackId !== trackId)) {
      this.claimPending = this.send({
        type: "claim", request_id: crypto.randomUUID(), revision, track_id: trackId,
        position_seconds: position, playing, repeat,
      });
      if (this.claimPending) {
        this.publish({ claimStatus: "pending" });
        this.lastSnapshotKey = key;
        this.lastSyncAt = Date.now();
      } else {
        this.publish({ claimStatus: "unconfirmed", lastError: "claim_not_sent" });
      }
      return;
    }
    const sent = this.send({ type: "state", track_id: trackId, position_seconds: position, playing, revision, repeat });
    if (sent) {
      this.lastSnapshotKey = key;
      this.lastSyncAt = Date.now();
      this.claimPending = true;
    }
  }

  sendCommand(action: "play" | "pause" | "next" | "previous" | "seek" | "repeat", target: string, positionSeconds?: number, repeat?: RepeatMode): void {
    if (!this.owner || !this.state.enabled) return;
    const command: Record<string, unknown> = {
      action,
      request_id: crypto.randomUUID(),
      revision: this.revision,
      target_device_id: target,
    };
    if (action === "seek") command.position_seconds = positionSeconds ?? 0;
    if (action === "repeat") command.repeat = repeat ?? "off";
    this.send({ type: "command", command });
  }

  transferTo(target: string): void {
    if (!this.state.enabled || !target) return;
    this.send({ type: "command", command: {
      action: "transfer", request_id: crypto.randomUUID(), revision: this.revision,
      new_device_id: target,
    } });
  }

  stop(): void {
    this.stopped = true;
    this.generation += 1;
    this.claimPending = false;
    this.revision = 0;
    this.owner = null;
    this.retryCount = 0;
    this.lastSnapshotKey = "";
    this.lastSyncAt = 0;
    this.cleanupSession?.();
    this.cleanupSession = null;
    this.unsubscribePlayback?.();
    this.unsubscribePlayback = null;
    if (this.retryTimer !== null) clearTimeout(this.retryTimer);
    if (this.syncTimer !== null) clearInterval(this.syncTimer);
    this.retryTimer = null;
    this.syncTimer = null;
    this.socket?.close(1000);
    this.socket = null;
    this.publish({ ...EMPTY });
  }
}
