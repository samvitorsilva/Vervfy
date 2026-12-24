"use client";

import { apiFetch, expectOk } from "@/lib/api/client";

// Keep signed capabilities in memory only. Never persist or log a lease.
export class AudioLeaseTimeoutError extends Error {
  constructor() {
    super("Playback lease request timed out");
    this.name = "AudioLeaseTimeoutError";
  }
}

export class AudioLease {
  private lease: { url: string; deadline: number } | null = null;
  private pending: Promise<string> | null = null;
  private pendingAbort: AbortController | null = null;
  private generation = 0;
  private timer: number | null = null;
  private abort = new AbortController();
  private disposed = false;
  private inlineSource: string | null = null;
  private b2Lease = false;

  private readonly b2Path: string | null;

  private get renewalMargin(): number {
    return this.b2Path || this.b2Lease
      ? this.purpose === "offline" ? 15_000 : 120_000
      : 120_000;
  }

  get provider(): "b2" | "supabase" { return this.b2Lease ? "b2" : "supabase"; }

  constructor(
    private readonly endpoint: string,
    private readonly purpose: "playback" | "offline" = "playback",
  ) {
    const url = new URL(endpoint, window.location.href);
    const b2 = /^\/api\/b2\/objects\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/lease$/.exec(url.pathname);
    this.b2Path = b2 ? `/api/b2/objects/${b2[1]}/content` : null;
    if (url.username || url.password || url.origin !== window.location.origin || !this.b2Path && !/^\/api\/tracks\/[^/]+\/playback-lease$/.test(url.pathname) || url.search || url.hash) {
      throw new Error("Invalid playback lease endpoint");
    }
  }

  async source(): Promise<string> {
    if (this.disposed) throw new DOMException("Playback cancelled", "AbortError");
    if (this.inlineSource) return this.inlineSource;
    if (this.lease && this.lease.deadline - performance.now() > this.renewalMargin) return this.lease.url;
    if (this.pending) return this.pending;
    const started = performance.now();
    const generation = this.generation;
    const requestAbort = new AbortController();
    this.pendingAbort = requestAbort;
    const onAbort = () => requestAbort.abort();
    this.abort.signal.addEventListener("abort", onAbort, { once: true });
    let timedOut = false;
    const timeout = window.setTimeout(() => {
      timedOut = true;
      requestAbort.abort();
    }, 10_000);
    const pending = (async () => {
      const endpoint = this.purpose === "offline"
        ? `${this.endpoint}?purpose=offline`
        : this.endpoint;
      let response: Response;
      try {
        response = await apiFetch(endpoint, {
          cache: "no-store", signal: requestAbort.signal,
        });
      } catch (error) {
        if (timedOut) throw new AudioLeaseTimeoutError();
        throw error;
      }
      if (generation !== this.generation || this.disposed) {
        throw new DOMException("Playback lease invalidated", "AbortError");
      }
      if (!this.b2Path && response.status === 409) {
        // Legacy audio stays on the authenticated application Range endpoint.
        // Never downgrade authentication errors to a redirect or public source.
        this.inlineSource = new URL(this.endpoint, window.location.href).href.replace(/\/playback-lease$/, "/stream");
        return this.inlineSource;
      }
      await expectOk(response);
      const data: unknown = await response.json();
      if (generation !== this.generation || this.disposed) {
        throw new DOMException("Playback lease invalidated", "AbortError");
      }
      if (!data || typeof data !== "object" || !("url" in data) || typeof data.url !== "string" ||
          !("expiresAt" in data) || typeof data.expiresAt !== "number" ||
          !("serverTime" in data) || typeof data.serverTime !== "number") {
        throw new Error("Invalid playback lease");
      }
      const isB2 = "provider" in data && data.provider === "b2";
      const url = new URL(data.url, window.location.href);
      const validity = (data.expiresAt - data.serverTime) * 1000;
      const margin = (isB2 || Boolean(this.b2Path)) && this.purpose === "offline" ? 15_000 : 120_000;
      const validPath = isB2
        ? /^\/api\/b2\/objects\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/content$/.test(url.pathname)
        : this.b2Path ? url.origin === window.location.origin && url.pathname === this.b2Path
          : url.pathname.startsWith("/storage/v1/object/sign/");
      if (!Number.isFinite(validity) || validity <= margin || validity > (isB2 || this.b2Path ? this.purpose === "offline" ? 61_000 : 901_000 : 901_000) ||
          url.username || url.password || url.hash ||
          (url.protocol !== "https:" && !(window.location.hostname === "127.0.0.1" && url.hostname === "127.0.0.1")) ||
          ((isB2 || this.b2Path) && url.origin !== window.location.origin) || !validPath) {
        throw new Error("Invalid playback lease");
      }
      this.b2Lease = isB2 || Boolean(this.b2Path);
      if (this.b2Lease && url.searchParams.get("purpose") !== this.purpose) {
        throw new Error("Invalid B2 lease purpose");
      }
      const maxLifetime = this.b2Lease
        ? this.purpose === "offline" ? 60_000 : 900_000
        : 900_000;
      const deadline = started + Math.min(validity, maxLifetime);
      if (this.disposed || generation !== this.generation || deadline - performance.now() <= this.renewalMargin) throw new Error("Playback lease unavailable");
      this.lease = { url: url.href, deadline };
      this.schedule();
      return url.href;
    })().finally(() => {
      window.clearTimeout(timeout);
      this.abort.signal.removeEventListener("abort", onAbort);
      if (this.pending === pending) {
        this.pending = null;
        this.pendingAbort = null;
      }
    });
    this.pending = pending;
    return this.pending;
  }

  warm(): void {
    // A failed proactive request leaves a healthy native stream alone. On demand,
    // the controller applies its bounded retry policy. apiFetch handles 401 teardown.
    void this.source().catch(() => {
      if (!this.disposed) this.schedule(30_000);
    });
  }

  invalidate(): void {
    this.generation += 1;
    this.pendingAbort?.abort();
    this.pendingAbort = null;
    this.pending = null;
    if (this.timer !== null) window.clearTimeout(this.timer);
    this.timer = null;
    this.lease = null;
    this.inlineSource = null;
    this.b2Lease = false;
  }

  dispose(): void {
    this.disposed = true;
    this.abort.abort();
    this.pendingAbort?.abort();
    this.pendingAbort = null;
    this.pending = null;
    this.generation += 1;
    if (this.timer !== null) window.clearTimeout(this.timer);
    this.timer = null;
    this.lease = null;
    this.inlineSource = null;
    this.b2Lease = false;
  }

  private schedule(retryDelay?: number): void {
    if (this.timer !== null) window.clearTimeout(this.timer);
    const delay = retryDelay ?? Math.max(1000, (this.lease?.deadline ?? 0) - performance.now() - this.renewalMargin);
    this.timer = window.setTimeout(() => { this.timer = null; this.warm(); }, delay);
  }
}
