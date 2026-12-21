const CACHE_NAME = "vervfy-next-shell-v7";
const SHELL_ASSETS = [
  "/offline.html",
  "/design-tokens.css",
  "/manifest.webmanifest",
  "/gemini-svg.svg?v=20261206",
  "/icon-192.png?v=20261206",
  "/icon-512.png?v=20261206",
  "/apple-icon.png?v=20261206",
];
const STATIC_CACHE_PREFIX = "vervfy-next-shell-";
const SHELL_ASSET_PATHS = new Set(
  SHELL_ASSETS.map((asset) => new URL(asset, self.location.origin).pathname),
);

function isExcludedRequest(request, url) {
  return (
    request.method !== "GET" ||
    url.origin !== self.location.origin ||
    url.pathname === "/api" ||
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/backend-auth/") ||
    url.pathname === "/logout" ||
    request.headers.has("range") ||
    ["audio", "video"].includes(request.destination) ||
    /\/(?:stream|audio)(?:\/|$)/i.test(url.pathname)
  );
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key.startsWith(STATIC_CACHE_PREFIX) && key !== CACHE_NAME)
            .map((key) => caches.delete(key)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);

  const b2PlaybackPath =
    request.method === "GET" &&
    url.origin === self.location.origin &&
    /^\/api\/b2\/objects\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/content$/.test(url.pathname) &&
    url.searchParams.get("purpose") === "playback";
  if (b2PlaybackPath) {
    event.respondWith(
      fetch(request).then(async (response) => {
        if (response.status === 429 && event.clientId) {
          try {
            const client = await self.clients.get(event.clientId);
            client?.postMessage({
              type: "vervfy:b2-playback-bandwidth-limit",
              path: url.pathname,
            });
          } catch {
            // A notification failure must not change the original media response.
          }
        }
        return response;
      }),
    );
    return;
  }

  if (isExcludedRequest(request, url)) return;

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).then(async (response) => {
        // The root page contains no account data; private library data is fetched
        // after client-side authentication. Keep only this public shell for launch.
        if (url.pathname === "/" && response.ok && response.type === "basic") {
          const cache = await caches.open(CACHE_NAME);
          await cache.put(new URL("/", self.location.origin).href, response.clone());
        }
        return response;
      }).catch(async () => {
        if (url.pathname === "/") {
          const appShell = await caches.match(new URL("/", self.location.origin).href);
          if (appShell) return appShell;
        }
        const offlinePage = await caches.match(
          new URL("/offline.html", self.location.origin).href,
        );
        return offlinePage ?? Response.error();
      }),
    );
    return;
  }

  const isStaticAsset =
    url.pathname.startsWith("/_next/static/") ||
    SHELL_ASSET_PATHS.has(url.pathname);
  if (!isStaticAsset) return;

  event.respondWith(
    caches.match(request).then((cached) => {
      if (cached) return cached;
      return fetch(request).then((response) => {
        const contentType = response.headers.get("content-type")?.toLowerCase() ?? "";
        if (
          response.ok &&
          response.type === "basic" &&
          !contentType.startsWith("audio/") &&
          !contentType.startsWith("video/")
        ) {
          const copy = response.clone();
          return caches.open(CACHE_NAME).then((cache) =>
            cache.put(request, copy).then(() => response),
          );
        }
        return response;
      });
    }),
  );
});
