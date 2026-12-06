import { expect, test } from "@playwright/test";

const brandAssetVersion = "20261206";

test.describe("mobile PWA branding", () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

  test("uses versioned official brand assets in page metadata and manifest", async ({ page }) => {
    await page.goto("/login");

    const favicon = page.locator('link[rel="icon"][href*="favicon.ico"]');
    await expect(favicon).toHaveAttribute("href", /\/favicon\.ico\?.+/);
    await expect(page.locator('link[rel="icon"][href*="gemini-svg.svg"]'))
      .toHaveAttribute("href", new RegExp(`gemini-svg\\.svg\\?v=${brandAssetVersion}`));
    await expect(page.locator('link[rel="icon"][href*="icon-192.png"]'))
      .toHaveAttribute("href", new RegExp(`icon-192\\.png\\?v=${brandAssetVersion}`));
    await expect(page.locator('link[rel="apple-touch-icon"]'))
      .toHaveAttribute("href", new RegExp(`apple-icon\\.png\\?v=${brandAssetVersion}`));

    const manifestHref = await page.locator('link[rel="manifest"]').getAttribute("href");
    expect(manifestHref).toBe("/manifest.webmanifest");
    const response = await page.request.get(manifestHref!);
    expect(response.ok()).toBe(true);
    const manifest = await response.json();
    expect(manifest.icons.map((icon: { src: string }) => icon.src)).toEqual([
      `/gemini-svg.svg?v=${brandAssetVersion}`,
      `/icon-192.png?v=${brandAssetVersion}`,
      `/icon-512.png?v=${brandAssetVersion}`,
    ]);

    for (const href of [
      favicon,
      page.locator('link[rel="icon"][href*="gemini-svg.svg"]'),
      page.locator('link[rel="icon"][href*="icon-192.png"]'),
      page.locator('link[rel="apple-touch-icon"]'),
    ]) {
      const path = await href.getAttribute("href");
      expect((await page.request.get(path!)).ok(), path!).toBe(true);
    }
  });

  test("replaces old shell caches without deleting offline music or user data", async ({ page }) => {
    await page.goto("/login");
    await page.evaluate(async () => {
      const oldShell = await caches.open("vervfy-next-shell-v6");
      await oldShell.put(new Request(new URL("/stale-logo", location.origin)), new Response("old"));
      const userCache = await caches.open("vervfy-user-media-fixture");
      await userCache.put(new Request(new URL("/offline-audio", location.origin)), new Response("saved"));

      await new Promise<void>((resolve, reject) => {
        const request = indexedDB.open("auralis-db", 2);
        request.onupgradeneeded = () => {
          const database = request.result;
          if (!database.objectStoreNames.contains("kv")) database.createObjectStore("kv");
          if (!database.objectStoreNames.contains("handles")) database.createObjectStore("handles");
          if (!database.objectStoreNames.contains("offlineTracks")) {
            database.createObjectStore("offlineTracks", { keyPath: "id" });
          }
        };
        request.onerror = () => reject(request.error);
        request.onblocked = () => reject(new Error("Offline storage upgrade was blocked"));
        request.onsuccess = () => {
          const database = request.result;
          const transaction = database.transaction("offlineTracks", "readwrite");
          transaction.objectStore("offlineTracks").put({
            id: "fixture:offline-track",
            accountId: "fixture",
            trackId: "offline-track",
            audio: new Blob(["saved audio"]),
          });
          transaction.oncomplete = () => {
            database.close();
            resolve();
          };
          transaction.onerror = () => reject(transaction.error);
          transaction.onabort = () => reject(transaction.error);
        };
      });

      const registration = await navigator.serviceWorker.register("/sw.js", {
        scope: "/",
        updateViaCache: "none",
      });
      await registration.update();
      await navigator.serviceWorker.ready;
    });

    await expect.poll(() => page.evaluate(() => navigator.serviceWorker.controller !== null)).toBe(true);
    await expect.poll(() => page.evaluate(async () => {
      const cache = await caches.open("vervfy-next-shell-v7");
      return Boolean(await cache.match("/icon-192.png?v=20261206"));
    })).toBe(true);

    const remaining = await page.evaluate(async () => {
      const cacheNames = await caches.keys();
      const userCache = await caches.open("vervfy-user-media-fixture");
      const savedAudio = await userCache.match(new URL("/offline-audio", location.origin));
      const database = await new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open("auralis-db");
        request.onerror = () => reject(request.error);
        request.onblocked = () => reject(new Error("Offline storage read was blocked"));
        request.onsuccess = () => resolve(request.result);
      });
      const tracks = await new Promise<string[]>((resolve, reject) => {
        const transaction = database.transaction("offlineTracks", "readonly");
        const request = transaction.objectStore("offlineTracks").getAll();
        request.onsuccess = () => {
          const ids = request.result.map((record: { id: string }) => record.id);
          database.close();
          resolve(ids);
        };
        request.onerror = () => reject(request.error);
      });
      return { cacheNames, hasSavedAudio: Boolean(savedAudio), tracks };
    });

    expect(remaining.cacheNames).toContain("vervfy-next-shell-v7");
    expect(remaining.cacheNames).not.toContain("vervfy-next-shell-v6");
    expect(remaining.cacheNames).toContain("vervfy-user-media-fixture");
    expect(remaining.hasSavedAudio).toBe(true);
    expect(remaining.tracks).toEqual(["fixture:offline-track"]);
  });
});
