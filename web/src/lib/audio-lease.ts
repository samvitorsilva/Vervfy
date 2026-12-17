"use client";

import { apiFetch, expectOk } from "@/lib/api/client";

// Keep signed capabilities in memory only. Never persist or log a lease.
export class AudioLease {
  private lease: { url: string; deadline: number } | null = null;
  private pending: Promise<string> | null = null;
  private timer: number | null = null;
  private abort = new AbortController();
  private disposed = false;
  private inlineSource: string | null = null;
  private b2Lease = false;

  private readonly b2Path: string | null;
  private readonly workerPath: string | null;

  private get renewalMargin(): number { return this.b2Path || this.b2Lease ? 15_000 : 120_000; }

  get provider(): "b2" | "supabase" { return this.b2Lease ? "b2" : "supabase"; }

  constructor(
    private readonly endpoint: string,
    private readonly purpose: "playback" | "offline" = "playback",
  ) {
    const url = new URL(endpoint, window.location.href);
    const b2 = /^\/api\/b2\/objects\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/lease$/.exec(url.pathname);
    this.b2Path = b2 ? `/api/b2/objects/${b2[1]}/content` : null;
    const worker = /^\/_audio\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/.exec(url.pathname);
    this.workerPath = worker ? `/_audio/${worker[1]}` : null;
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
    const requestAbort = new AbortController();
    const onAbort = () => requestAbort.abort();
    this.abort.signal.addEventListener("abort", onAbort, { once: true });
    const timeout = window.setTimeout(() => requestAbort.abort(), 10_000);
    this.pending = (async () => {
      const endpoint = this.purpose === "offline"
        ? `${this.endpoint}?purpose=offline`
        : this.endpoint;
      const response = await apiFetch(endpoint, {
        cache: "no-store", signal: requestAbort.signal,
      });
      if (!this.b2Path && response.status === 409) {
        // Legacy audio stays on the authenticated application Range endpoint.
        // Never downgrade authentication errors to a redirect or public source.
        if (this.disposed) throw new DOMException("Playback cancelled", "AbortError");
        this.inlineSource = new URL(this.endpoint, window.location.href).href.replace(/\/playback-lease$/, "/stream");
        return this.inlineSource;
      }
      await expectOk(response);
      const data: unknown = await response.json();
      if (!data || typeof data !== "object" || !("url" in data) || typeof data.url !== "string" ||
          !("expiresAt" in data) || typeof data.expiresAt !== "number" ||
          !("serverTime" in data) || typeof data.serverTime !== "number") {
        throw new Error("Invalid playback lease");
      }
      const isB2 = "provider" in data && data.provider === "b2";
      const url = new URL(data.url, window.location.href);
      const validity = (data.expiresAt - data.serverTime) * 1000;
      const isWorker = Boolean(this.workerPath) || url.pathname.startsWith("/_audio/");
      const margin = isB2 || isWorker ? 15_000 : this.renewalMargin;
      const validPath = isWorker
        ? /^\/_audio\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(url.pathname)
        : isB2
          ? /^\/api\/b2\/objects\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/content$/.test(url.pathname)
          : this.b2Path ? url.origin === window.location.origin && url.pathname === this.b2Path
            : url.pathname.startsWith("/storage/v1/object/sign/");
      if (!Number.isFinite(validity) || validity <= margin || validity > (isB2 || this.b2Path || isWorker ? 61_000 : 901_000) ||
          url.username || url.password || url.hash ||
          (url.protocol !== "https:" && !(window.location.hostname === "127.0.0.1" && url.hostname === "127.0.0.1")) ||
          ((isB2 || this.b2Path || isWorker) && url.origin !== window.location.origin) || !validPath) {
        throw new Error("Invalid playback lease");
      }
      this.b2Lease = isB2 || Boolean(this.b2Path) || isWorker;
      if (this.b2Lease && url.searchParams.get("purpose") !== this.purpose) {
        throw new Error("Invalid B2 lease purpose");
      }
      const deadline = started + Math.min(validity, this.b2Lease ? 60_000 : 900_000);
      if (this.disposed || deadline - performance.now() <= (this.b2Lease ? 15_000 : 120_000)) throw new Error("Playback lease unavailable");
      this.lease = { url: url.href, deadline };
      this.schedule();
      return url.href;
    })().finally(() => {
      window.clearTimeout(timeout);
      this.abort.signal.removeEventListener("abort", onAbort);
      this.pending = null;
    });
    return this.pending;
  }

  warm(): void {
    // A failed proactive request leaves a healthy native stream alone. On demand,
    // the controller applies its bounded retry policy. apiFetch handles 401 teardown.
    void this.source().catch(() => {
      if (!this.disposed) this.schedule(30_000);
    });
  }

  invalidate(): void { this.lease = null; this.inlineSource = null; this.b2Lease = false; }

  dispose(): void {
    this.disposed = true;
    this.abort.abort();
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
