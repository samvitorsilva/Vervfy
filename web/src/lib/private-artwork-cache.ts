"use client";

const DATABASE_NAME = "vervfy-private-artwork";
const DATABASE_VERSION = 1;
const STORE_NAME = "artwork";
const MAX_ENTRY_BYTES = 8 * 1024 * 1024;
const MAX_CONCURRENT_ARTWORK_FETCHES = 6;
export const MAX_ACCOUNT_ARTWORK_CACHE_BYTES = 32 * 1024 * 1024;
export const MAX_ACCOUNT_ARTWORK_CACHE_ENTRIES = 256;
export const PRIVATE_ARTWORK_INVALIDATED = "vervfy:artwork-invalidated";

interface ArtworkCacheEntry {
  id: string;
  accountId: string;
  source: string;
  blob: Blob;
  size: number;
  savedAt: number;
}

const inFlight = new Map<string, Promise<Blob | null>>();
const queuedArtworkFetches: Array<() => void> = [];
let activeArtworkFetches = 0;
let databasePromise: Promise<IDBDatabase> | null = null;
let cacheGeneration = 0;

function withArtworkFetchSlot<T>(operation: () => Promise<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const run = () => {
      activeArtworkFetches += 1;
      void (async () => {
        try {
          resolve(await operation());
        } catch (error) {
          reject(error);
        } finally {
          activeArtworkFetches -= 1;
          queuedArtworkFetches.shift()?.();
        }
      })();
    };
    if (activeArtworkFetches < MAX_CONCURRENT_ARTWORK_FETCHES) run();
    else queuedArtworkFetches.push(run);
  });
}

export function planArtworkCacheWrite(
  existing: Pick<ArtworkCacheEntry, "id" | "size" | "savedAt">[],
  id: string,
  size: number,
  limit = MAX_ACCOUNT_ARTWORK_CACHE_BYTES,
  maxEntries = MAX_ACCOUNT_ARTWORK_CACHE_ENTRIES,
): { removeIds: string[]; store: boolean } {
  if (size <= 0 || size > MAX_ENTRY_BYTES || size > limit) {
    return { removeIds: [], store: false };
  }
  const entries = existing.filter((entry) => entry.id !== id).sort((a, b) => a.savedAt - b.savedAt);
  let bytes = entries.reduce((total, entry) => total + entry.size, 0);
  const removeIds: string[] = [];
  for (const entry of entries) {
    if (
      bytes + size <= limit &&
      entries.length - removeIds.length + 1 <= maxEntries
    ) break;
    removeIds.push(entry.id);
    bytes -= entry.size;
  }
  return {
    removeIds,
    store: bytes + size <= limit && entries.length - removeIds.length + 1 <= maxEntries,
  };
}

export function artworkCacheEntryId(accountId: string, source: string): string {
  return `${encodeURIComponent(accountId)}:${source}`;
}

export function dedupeArtworkRequest<T>(
  requests: Map<string, Promise<T>>,
  key: string,
  load: () => Promise<T>,
): Promise<T> {
  const pending = requests.get(key);
  if (pending) return pending;
  const request = load().finally(() => {
    if (requests.get(key) === request) requests.delete(key);
  });
  requests.set(key, request);
  return request;
}

function cacheableSource(accountId: string, source: string): { id: string; url: URL } | null {
  if (!accountId || typeof window === "undefined" || typeof indexedDB === "undefined") {
    return null;
  }
  try {
    const url = new URL(source, window.location.href);
    if (url.origin !== window.location.origin) return null;
    if (!/^\/api\/(?:tracks\/[A-Za-z0-9_-]+\/cover|b2\/objects\/tracks\/[A-Za-z0-9_-]+\/artwork)$/.test(url.pathname)) {
      return null;
    }
    url.hash = "";
    const normalized = `${url.pathname}${url.search}`;
    return { id: artworkCacheEntryId(accountId, normalized), url };
  } catch {
    return null;
  }
}

function openDatabase(): Promise<IDBDatabase> {
  if (databasePromise) return databasePromise;
  databasePromise = new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE_NAME, DATABASE_VERSION);
    request.onupgradeneeded = () => {
      const database = request.result;
      if (!database.objectStoreNames.contains(STORE_NAME)) {
        database.createObjectStore(STORE_NAME, { keyPath: "id" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => {
      databasePromise = null;
      reject(request.error ?? new Error("Could not open artwork cache."));
    };
    request.onblocked = () => {
      databasePromise = null;
      reject(new Error("Artwork cache is busy in another tab."));
    };
  });
  return databasePromise;
}

async function readEntry(id: string, accountId: string): Promise<ArtworkCacheEntry | null> {
  const database = await openDatabase();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, "readonly");
    const request = transaction.objectStore(STORE_NAME).get(id);
    request.onsuccess = () => {
      const entry = request.result as ArtworkCacheEntry | undefined;
      resolve(
        entry && entry.accountId === accountId && entry.blob instanceof Blob
          ? entry
          : null,
      );
    };
    request.onerror = () => reject(request.error ?? new Error("Could not read artwork cache."));
    transaction.onabort = () => reject(transaction.error ?? new Error("Could not read artwork cache."));
  });
}

async function writeEntry(entry: ArtworkCacheEntry): Promise<void> {
  if (entry.size <= 0 || entry.size > MAX_ENTRY_BYTES) return;
  const database = await openDatabase();
  await new Promise<void>((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, "readwrite");
    const store = transaction.objectStore(STORE_NAME);
    const prefix = `${encodeURIComponent(entry.accountId)}:`;
    const cursorRequest = store.openCursor(IDBKeyRange.bound(prefix, `${prefix}\uffff`));
    cursorRequest.onsuccess = () => {
      const cursor = cursorRequest.result;
      if (cursor) {
        cursor.continue();
        return;
      }
      const current = (store.getAll(IDBKeyRange.bound(prefix, `${prefix}\uffff`)));
      current.onsuccess = () => {
        const entries = current.result as ArtworkCacheEntry[];
        const plan = planArtworkCacheWrite(entries, entry.id, entry.size);
        for (const id of plan.removeIds) store.delete(id);
        if (plan.store) store.put(entry);
      };
      current.onerror = () => {
        try { transaction.abort(); } catch { /* Already complete. */ }
      };
    };
    cursorRequest.onerror = () => {
      try { transaction.abort(); } catch { /* Already complete. */ }
    };
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error ?? new Error("Could not save artwork cache."));
    transaction.onabort = () => reject(transaction.error ?? new Error("Could not save artwork cache."));
  });
}

async function loadArtwork(accountId: string, source: string, id: string, url: URL): Promise<Blob | null> {
  const cached = await readEntry(id, accountId);
  if (cached) return cached.blob;
  const generation = cacheGeneration;
  const blob = await withArtworkFetchSlot(async () => {
    if (generation !== cacheGeneration) return null;
    const response = await fetch(url.href, {
      credentials: "same-origin",
      cache: "no-store",
    });
    if (!response.ok || new URL(response.url).origin !== window.location.origin) return null;
    const contentType = response.headers.get("content-type")?.toLowerCase() ?? "";
    if (!contentType.startsWith("image/")) return null;
    const responseBlob = await response.blob();
    return responseBlob.size ? responseBlob : null;
  });
  if (!blob) return null;
  if (generation === cacheGeneration && blob.size <= MAX_ENTRY_BYTES) {
    try {
      // Resolve only after IndexedDB confirms persistence. This prevents an image
      // that just appeared on screen from being lost when the app is closed
      // immediately before going offline.
      await writeEntry({
        id,
        accountId,
        source: `${url.pathname}${url.search}`,
        blob,
        size: blob.size,
        savedAt: Date.now(),
      });
    } catch (error) {
      console.warn("Could not save private artwork to the browser cache.", error);
    }
  }
  return blob;
}

/** Read or fetch one same-origin artwork URL, sharing concurrent reads per account. */
export function getPrivateArtwork(accountId: string, source: string): Promise<Blob | null> {
  const target = cacheableSource(accountId, source);
  if (!target) return Promise.resolve(null);
  return dedupeArtworkRequest(inFlight, target.id, () =>
    loadArtwork(accountId, source, target.id, target.url).catch(() => null),
  );
}

/** Drop every account's private image data on logout/session invalidation. */
export async function clearPrivateArtworkCache(options: { strict?: boolean } = {}): Promise<void> {
  cacheGeneration += 1;
  inFlight.clear();
  try {
    const database = await openDatabase();
    await new Promise<void>((resolve, reject) => {
      const transaction = database.transaction(STORE_NAME, "readwrite");
      transaction.objectStore(STORE_NAME).clear();
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error ?? new Error("Could not clear artwork cache."));
      transaction.onabort = () => reject(transaction.error ?? new Error("Could not clear artwork cache."));
    });
  } catch (reason) {
    // Logout remains best-effort, but account deletion must report incomplete erasure.
    if (options.strict) throw reason;
  }
}

export async function invalidatePrivateArtworkForTrack(
  accountId: string,
  trackId: string,
): Promise<void> {
  if (!accountId) return;
  const accountPrefix = `${encodeURIComponent(accountId)}:`;
  const trackPrefix = `/api/tracks/${encodeURIComponent(trackId)}/cover`;
  cacheGeneration += 1;
  for (const key of inFlight.keys()) {
    if (key.startsWith(accountPrefix) && key.slice(accountPrefix.length).startsWith(trackPrefix)) {
      inFlight.delete(key);
    }
  }
  try {
    if (typeof indexedDB === "undefined") throw new Error("Artwork cache is unavailable.");
    const database = await openDatabase();
    await new Promise<void>((resolve, reject) => {
      const transaction = database.transaction(STORE_NAME, "readwrite");
      const request = transaction.objectStore(STORE_NAME).openCursor(
        IDBKeyRange.bound(accountPrefix, `${accountPrefix}\uffff`),
      );
      request.onsuccess = () => {
        const cursor = request.result;
        if (!cursor) return;
        const entry = cursor.value as ArtworkCacheEntry;
        if (entry.source.startsWith(trackPrefix)) cursor.delete();
        cursor.continue();
      };
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error ?? new Error("Could not invalidate artwork."));
      transaction.onabort = () => reject(transaction.error ?? new Error("Could not invalidate artwork."));
    });
  } catch {
    // The updated artwork remains available from the authenticated server route.
  }
  window.dispatchEvent(
    new CustomEvent(PRIVATE_ARTWORK_INVALIDATED, { detail: { accountId, trackId } }),
  );
}
