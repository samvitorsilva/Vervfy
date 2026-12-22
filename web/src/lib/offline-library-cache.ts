const DATABASE = "auralis-db";
const VERSION = 2;
const STORE = "kv";
const SECRET_KEY = "vervfy:b2-cache-session";

interface CipherRecord { accountId: string; iv: string; data: string; mimeType?: string }

function openDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE, VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE);
      if (!db.objectStoreNames.contains("handles")) db.createObjectStore("handles");
      if (!db.objectStoreNames.contains("offlineTracks")) db.createObjectStore("offlineTracks", { keyPath: "id" });
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Offline storage could not be opened."));
    request.onblocked = () => reject(new Error("Offline storage is busy in another tab."));
  });
}

function decodeBase64(value: string): Uint8Array<ArrayBuffer> { return Uint8Array.from(atob(value), (char) => char.charCodeAt(0)); }
function encodeBase64(value: Uint8Array<ArrayBufferLike>): string { return btoa(String.fromCharCode(...value)); }

async function keyFor(accountId: string, secret: string): Promise<CryptoKey> {
  const [sessionId, encoded] = secret.split(".");
  if (!sessionId || !encoded) throw new Error("Offline session key is invalid.");
  const raw = decodeBase64(encoded);
  if (raw.byteLength !== 32) throw new Error("Offline session key is invalid.");
  return crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
}

export async function writeOfflineValue<T>(accountId: string, name: string, value: T): Promise<void> {
  const secret = localStorage.getItem(SECRET_KEY);
  if (!secret || !accountId) throw new Error("Offline session ended.");
  const key = await keyFor(accountId, secret);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const aad = new TextEncoder().encode(`${accountId}:${name}`);
  const cipher = await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: aad }, key,
    new TextEncoder().encode(JSON.stringify(value)));
  const record: CipherRecord = { accountId, iv: encodeBase64(iv), data: encodeBase64(new Uint8Array(cipher)) };
  const db = await openDatabase();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(record, `vervfy:offline:${accountId}:${name}`);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error("Offline data could not be saved."));
    tx.onabort = () => reject(tx.error ?? new Error("Offline data could not be saved."));
  }).finally(() => db.close());
}

export async function readOfflineValue<T>(accountId: string, name: string): Promise<T | null> {
  const secret = localStorage.getItem(SECRET_KEY);
  if (!secret || !accountId) return null;
  const db = await openDatabase();
  const record = await new Promise<CipherRecord | undefined>((resolve, reject) => {
    const tx = db.transaction(STORE, "readonly");
    const request = tx.objectStore(STORE).get(`vervfy:offline:${accountId}:${name}`);
    request.onsuccess = () => resolve(request.result as CipherRecord | undefined);
    request.onerror = () => reject(request.error ?? new Error("Offline data could not be read."));
    tx.oncomplete = () => db.close();
    tx.onabort = () => { db.close(); reject(tx.error ?? new Error("Offline data could not be read.")); };
  });
  if (!record || record.accountId !== accountId) return null;
  const key = await keyFor(accountId, secret);
  const plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: decodeBase64(record.iv),
    additionalData: new TextEncoder().encode(`${accountId}:${name}`) }, key, decodeBase64(record.data));
  if (localStorage.getItem(SECRET_KEY) !== secret) throw new Error("Offline session ended.");
  return JSON.parse(new TextDecoder().decode(plain)) as T;
}

export async function writeOfflineBlob(accountId: string, name: string, blob: Blob): Promise<void> {
  const secret = localStorage.getItem(SECRET_KEY);
  if (!secret || !accountId) throw new Error("Offline session ended.");
  const key = await keyFor(accountId, secret);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const aad = new TextEncoder().encode(`${accountId}:${name}`);
  const data = await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: aad }, key, await blob.arrayBuffer());
  const record: CipherRecord = { accountId, iv: encodeBase64(iv), data: encodeBase64(new Uint8Array(data)), mimeType: blob.type };
  const db = await openDatabase();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(record, `vervfy:offline:${accountId}:${name}`);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error("Offline image could not be saved."));
    tx.onabort = () => reject(tx.error ?? new Error("Offline image could not be saved."));
  }).finally(() => db.close());
}

export async function readOfflineBlob(accountId: string, name: string): Promise<Blob | null> {
  const secret = localStorage.getItem(SECRET_KEY);
  if (!secret || !accountId) return null;
  const db = await openDatabase();
  const record = await new Promise<CipherRecord | undefined>((resolve, reject) => {
    const tx = db.transaction(STORE, "readonly");
    const request = tx.objectStore(STORE).get(`vervfy:offline:${accountId}:${name}`);
    request.onsuccess = () => resolve(request.result as CipherRecord | undefined);
    request.onerror = () => reject(request.error ?? new Error("Offline image could not be read."));
    tx.oncomplete = () => db.close();
    tx.onabort = () => { db.close(); reject(tx.error ?? new Error("Offline image could not be read.")); };
  });
  if (!record || record.accountId !== accountId) return null;
  const key = await keyFor(accountId, secret);
  const data = await crypto.subtle.decrypt({ name: "AES-GCM", iv: decodeBase64(record.iv),
    additionalData: new TextEncoder().encode(`${accountId}:${name}`) }, key, decodeBase64(record.data));
  if (localStorage.getItem(SECRET_KEY) !== secret) throw new Error("Offline session ended.");
  return new Blob([data], { type: record.mimeType ?? "application/octet-stream" });
}
