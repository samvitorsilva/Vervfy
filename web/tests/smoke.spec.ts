import { expect, test, type Locator, type Page, type Route } from "@playwright/test";

const username = process.env.PLAYWRIGHT_USERNAME;
const password = process.env.PLAYWRIGHT_PASSWORD;
const externalBackend = Boolean(process.env.PLAYWRIGHT_BACKEND_URL);
const externalApp = Boolean(process.env.PLAYWRIGHT_EXTERNAL_APP);
const mockBackend = process.env.PLAYWRIGHT_MOCK_BACKEND_URL ?? "http://127.0.0.1:8100";

test.beforeEach(async ({ context }) => {
  if (!externalBackend && !externalApp && process.env.PLAYWRIGHT_USE_PRODUCTION_SERVER === "1") {
    await context.route("https://audio-test.supabase.co/**", async route => {
      const response = await route.fetch({ url: route.request().url().replace("https://audio-test.supabase.co", mockBackend) });
      await route.fulfill({ response });
    });
  }
});

function makeWav(seconds = 6): Buffer {
  const sampleRate = 22_050;
  const sampleCount = sampleRate * seconds;
  const dataSize = sampleCount * 2;
  const wav = Buffer.alloc(44 + dataSize);

  wav.write("RIFF", 0);
  wav.writeUInt32LE(36 + dataSize, 4);
  wav.write("WAVE", 8);
  wav.write("fmt ", 12);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(sampleRate, 24);
  wav.writeUInt32LE(sampleRate * 2, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write("data", 36);
  wav.writeUInt32LE(dataSize, 40);

  for (let index = 0; index < sampleCount; index += 1) {
    const sample = Math.sin((2 * Math.PI * 440 * index) / sampleRate) * 0.15;
    wav.writeInt16LE(Math.round(sample * 32_767), 44 + index * 2);
  }
  return wav;
}

test("document language follows the saved locale and language changes", async ({ page }) => {
  test.skip(
    externalApp,
    "This regression test checks the local server-rendered document language.",
  );
  await page.goto("/login");
  await page.evaluate(() => {
    localStorage.removeItem("vervfy:language");
    document.cookie = "vervfy-language=fr; Path=/";
  });
  await page.reload();

  await expect(page.locator("html")).toHaveAttribute("lang", "fr");
  await expect(page.getByRole("heading", { name: "Bon retour" })).toBeVisible();
  const languageSelect = page.locator(".auth-language-select select");
  for (const [value, language, heading] of [
    ["es", "es", "Qué bueno verte de nuevo"],
    ["pt-BR", "pt-BR", "Que bom ter você de volta!"],
    ["en", "en", "Welcome back"],
    ["fr", "fr", "Bon retour"],
  ]) {
    await languageSelect.selectOption(value);
    await expect(page.locator("html")).toHaveAttribute("lang", language);
    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
  }
});

test("public routes have useful metadata, a working footer, and a branded 404", async ({
  page,
}) => {
  await page.goto("/login");
  await expect(page).toHaveTitle("Log in | Vervfy");
  await expect(page.locator('meta[name="description"]')).toHaveAttribute(
    "content",
    "Log in to your Vervfy account to access your music library.",
  );
  await expect(page.locator(".site-footer")).toContainText(
    `© ${new Date().getFullYear()} Vervfy`,
  );
  await expect(
    page.locator(".site-footer a").filter({ hasText: "View credits" }),
  ).toHaveAttribute("href", "/credits");
  await expect(
    page.locator(".site-footer a").filter({ hasText: "Privacy Policy" }),
  ).toHaveAttribute("href", "/privacy");
  await expect(
    page.locator(".site-footer a").filter({ hasText: "Terms and Conditions" }),
  ).toHaveAttribute("href", "/terms");

  await page.goto("/register");
  await expect(page).toHaveTitle("Create an account | Vervfy");
  await page.goto("/credits");
  await expect(page).toHaveTitle("Credits and data sources | Vervfy");
  await page.goto("/privacy");
  await expect(page).toHaveTitle("Privacy Policy | Vervfy");
  await expect(page.getByRole("heading", { name: "Privacy Policy" })).toBeVisible();
  await expect(
    page.getByText(/This document describes the current implementation/),
  ).toBeVisible();
  await expect(
    page.getByText(/Google sign-in requests OpenID Connect identity/),
  ).toBeVisible();
  await expect(
    page.getByText(/not a promise of immediate physical erasure/),
  ).toBeVisible();
  const privacyContactLinks = page.getByRole("link", { name: "vervfy.dev@proton.me" });
  await expect(privacyContactLinks).toHaveCount(2);
  for (let index = 0; index < 2; index += 1) {
    await expect(privacyContactLinks.nth(index)).toHaveAttribute(
      "href",
      "mailto:vervfy.dev@proton.me",
    );
  }
  await page.goto("/terms");
  await expect(page).toHaveTitle("Terms and Conditions | Vervfy");
  await expect(page.getByRole("heading", { name: "Terms and Conditions" })).toBeVisible();
  await expect(
    page.getByText(/does not provide a licensed music catalogue/),
  ).toBeVisible();
  await expect(page.getByText(/restrict or suspend an account/)).toBeVisible();
  await expect(
    page.getByText(/Nothing here limits mandatory consumer or data-protection rights/),
  ).toBeVisible();
  await expect(page.getByRole("link", { name: "Privacy Policy" }).first()).toHaveAttribute(
    "href",
    "/privacy",
  );
  const manifestResponse = await page.request.get("/manifest.webmanifest");
  expect(manifestResponse.ok()).toBe(true);
  const manifest = await manifestResponse.json();
  expect(manifest.icons).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ src: "/icon-192.png?v=20261206", sizes: "192x192" }),
      expect.objectContaining({ src: "/icon-512.png?v=20261206", sizes: "512x512" }),
    ]),
  );
  for (const iconPath of ["/favicon.ico", "/apple-icon.png", "/icon-192.png", "/icon-512.png"]) {
    expect((await page.request.get(iconPath)).ok(), iconPath).toBe(true);
  }

  const missingPage = await page.goto("/this-page-does-not-exist");
  expect(missingPage?.status()).toBe(404);
  await expect(page).toHaveTitle("Page not found | Vervfy");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await expect(page.getByRole("link", { name: /Back to Vervfy/ })).toHaveAttribute(
    "href",
    "/",
  );
});

test("account settings expose privacy requests and clear cached lyrics on deletion", async ({
  page,
}) => {
  const baseURL = process.env.PLAYWRIGHT_INTERNAL_BASE_URL ?? String(test.info().project.use.baseURL);
  await page.route(/^https:\/\//, route => route.abort());
  await page.route("**/api/me", route => route.fulfill({ json: {
    id: "playwright-user", username: "playwright", email: "playwright@example.test",
    has_password: true, google_linked: false, google_oauth_enabled: false,
    created_at: 1700000000, photo_url: "/api/account/photo", track_count: 0,
  } }));
  await page.route("**/api/config", route => route.fulfill({ json: { lyrics_provider_lrclib: true } }));
  await page.context().addCookies([
    { name: "vervfy_playwright_session", value: "authenticated", url: baseURL! },
    { name: "auralis_session", value: "test-ui-hint", url: baseURL! },
  ]);
  await page.goto("/login", { waitUntil: "domcontentloaded" });
  await page.evaluate(() => {
    localStorage.setItem(
      "vervfy:lrclib:v4:cached-track",
      JSON.stringify({ savedAt: Date.now(), lyrics: { text: "cached lyrics" } }),
    );
  });
  await page.evaluate(
    () =>
      new Promise<void>((resolve, reject) => {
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
        request.onsuccess = () => {
          const database = request.result;
          const transaction = database.transaction("offlineTracks", "readwrite");
          const store = transaction.objectStore("offlineTracks");
          store.put({
            id: "playwright-user:offline-track",
            accountId: "playwright-user",
            trackId: "offline-track",
            audio: new Blob(["account audio"]),
          });
          store.put({
            id: "another-user:offline-track",
            accountId: "another-user",
            trackId: "offline-track",
            audio: new Blob(["other account audio"]),
          });
          transaction.oncomplete = () => {
            database.close();
            resolve();
          };
          transaction.onerror = () => reject(transaction.error);
          transaction.onabort = () => reject(transaction.error);
        };
      }),
  );
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await page.getByRole("button", { name: "Open account" }).click();

  await expect(page.getByRole("heading", { name: "Privacy & data requests" })).toBeVisible();
  await expect(page.getByRole("link", { name: "View privacy options" })).toHaveAttribute(
    "href",
    "/privacy",
  );
  await page.getByRole("button", { name: "Delete account" }).first().click();
  await page.getByLabel("Current password").fill("playwright-test-password");
  await page.getByLabel("Type DELETE to confirm").fill("DELETE");
  await page.route("**/api/account", async (route) => {
    if (route.request().method() === "DELETE") {
      await route.fulfill({ json: { ok: true } });
      return;
    }
    await route.continue();
  });
  await page.getByRole("button", { name: "Hold to delete account" }).focus();
  await page.keyboard.down("Space");

  await expect(page).toHaveURL(/\/login\?account_deleted=1$/);
  await page.keyboard.up("Space");
  await expect
    .poll(() =>
      page.evaluate(() =>
        localStorage.getItem("vervfy:lrclib:v4:cached-track"),
      ),
    )
    .toBeNull();
  await expect
    .poll(() =>
      page.evaluate(
        () =>
          new Promise<string[]>((resolve, reject) => {
            const request = indexedDB.open("auralis-db", 2);
            request.onerror = () => reject(request.error);
            request.onsuccess = () => {
              const database = request.result;
              const transaction = database.transaction("offlineTracks", "readonly");
              const read = transaction.objectStore("offlineTracks").getAll();
              read.onsuccess = () => {
                resolve(
                  read.result.map(
                    (record: { accountId: string }) => record.accountId,
                  ),
                );
              };
              read.onerror = () => reject(read.error);
              transaction.oncomplete = () => database.close();
            };
          }),
      ),
    )
    .toEqual(["another-user"]);
});

test("brand logo returns to the library view", async ({ page }) => {
  await logInToMockLibrary(page);
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toBeVisible();
  await expect(page.locator(".view-title")).toHaveText("Library");
  await expect(page.locator(".home-profile-avatar")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Your library is empty" })).toBeVisible();
  await page.getByRole("navigation", { name: "Main navigation" })
    .getByRole("button", { name: "Playlists" })
    .click();
  await expect(page.locator(".view-title")).toHaveText("Playlists");
  await page.getByRole("link", { name: "Vervfy" }).click();
  await expect(page.locator(".view-title")).toHaveText("Library");
});

async function loadMockPlaybackTrack(
  page: Page,
  title: string,
  trackNumber: number,
  artist = "Vervfy Test Artist",
): Promise<Locator> {
  const id = `playwright-track-${trackNumber}`;
  await page.route("**/api/tracks", (route) =>
    route.fulfill({
      json: {
        tracks: [
          {
            id,
            title,
            artist,
            album: "Playwright Test Album",
            duration: 30,
            has_cover: false,
            cover_source: "placeholder",
            cover_url: `/api/tracks/${id}/cover`,
            stream_url: `/api/tracks/${id}/stream`,
            custom_lyrics: null,
          },
        ],
      },
    }),
  );
  await page.reload();
  const trackCard = page.locator(".card").filter({ hasText: title });
  await expect(trackCard).toBeVisible();
  return trackCard;
}

async function logInToMockLibrary(page: Page): Promise<void> {
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
}

test("private artwork loads lazily and reuses the account-scoped cache", async ({ page }) => {
  test.skip(externalApp || externalBackend, "This cache test uses the local mock backend.");
  const covers = Array.from({ length: 20 }, (_, index) => {
    const hasCover = index >= 18;
    const id = `art-cache-track-${index}`;
    return {
      id,
      title: index === 19
        ? "Cached artwork track"
        : index === 18
          ? "Cached artwork sibling"
          : `Artwork list track ${index}`,
      artist: "Cache Test Artist",
      album: "Cache Test Album",
      duration: 30,
      has_cover: hasCover,
      cover_source: hasCover ? "user" : "placeholder",
      cover_url: hasCover ? "/api/tracks/art-cache-shared/cover" : "",
      stream_url: `/api/tracks/${id}/stream`,
      custom_lyrics: null,
    };
  });
  let artworkRequests = 0;
  const imageBytes = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGMUCahgwAaYsIoOWgkAsMwA7Nwb4ScAAAAASUVORK5CYII=",
    "base64",
  );
  await page.route("**/api/tracks", (route) => route.fulfill({ json: { tracks: covers } }));
  await page.route("**/api/tracks/art-cache-shared/cover**", async (route) => {
    artworkRequests += 1;
    await route.fulfill({ contentType: "image/png", body: imageBytes });
  });
  await logInToMockLibrary(page);
  const track = page.locator(".card").filter({ hasText: "Cached artwork track" });
  const sibling = page.locator(".card").filter({ hasText: "Cached artwork sibling" });
  await expect(track).toBeVisible();
  await expect(sibling).toBeVisible();
  await expect.poll(() => artworkRequests).toBe(0);
  await track.scrollIntoViewIfNeeded();
  await expect.poll(() => artworkRequests).toBe(1);
  await expect(track.locator("img.media-image")).toHaveAttribute("src", /^blob:/);
  await expect(sibling.locator("img.media-image")).toHaveAttribute("src", /^blob:/);

  await page.reload();
  const reloadedTrack = page.locator(".card").filter({ hasText: "Cached artwork track" });
  const reloadedSibling = page.locator(".card").filter({ hasText: "Cached artwork sibling" });
  await expect(reloadedTrack).toBeVisible();
  await expect(reloadedSibling).toBeVisible();
  await reloadedTrack.scrollIntoViewIfNeeded();
  await expect(reloadedTrack.locator("img.media-image")).toHaveAttribute("src", /^blob:/);
  await expect(reloadedSibling.locator("img.media-image")).toHaveAttribute("src", /^blob:/);
  expect(artworkRequests).toBe(1);

  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect
    .poll(() =>
      page.evaluate(async () => (await fetch("/api/me", { cache: "no-store" })).status),
    )
    .toBe(401);
  await expect.poll(() => page.evaluate(async () => {
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open("vervfy-private-artwork", 1);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
    const count = await new Promise<number>((resolve, reject) => {
      const transaction = database.transaction("artwork", "readonly");
      const request = transaction.objectStore("artwork").count();
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      transaction.oncomplete = () => database.close();
    });
    return count;
  })).toBe(0);
});

test("permanent API client errors are not retried", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This retry regression test uses the local mock backend.",
  );
  let trackRequests = 0;
  await page.route("**/api/tracks", async (route) => {
    trackRequests += 1;
    await route.fulfill({
      status: 422,
      contentType: "application/json",
      body: JSON.stringify({ detail: "Invalid request" }),
    });
  });
  await logInToMockLibrary(page);
  await expect.poll(() => trackRequests).toBeGreaterThan(0);
  const initialRequests = trackRequests;
  await page.waitForTimeout(2_500);
  expect(trackRequests).toBe(initialRequests);
});

async function loadMockPlaybackQueue(
  page: Page,
  titles: string[],
  firstTrackNumber: number,
  coverSource: "placeholder" | "musicbrainz" = "placeholder",
): Promise<Locator[]> {
  const tracks = titles.map((title, index) => {
    const id = `playwright-track-${firstTrackNumber + index}`;
    return {
      id,
      title,
      artist: "Vervfy Test Artist",
      album: "Playwright Test Album",
      duration: 6,
      has_cover: false,
      cover_source: coverSource,
      cover_url: `/api/tracks/${id}/cover`,
      stream_url: `/api/tracks/${id}/stream`,
      custom_lyrics: null,
    };
  });
  await page.route("**/api/tracks", (route) =>
    route.fulfill({ json: { tracks } }),
  );
  await page.route("**/api/tracks/*/stream", (route) =>
    route.fulfill({ contentType: "audio/wav", body: makeWav() }),
  );
  await page.reload();
  const cards = titles.map((title) =>
    page.locator(".card").filter({ hasText: title }),
  );
  for (const card of cards) await expect(card).toBeVisible();
  return cards;
}

test("playlist add-songs dialog searches and filters the library", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playlist test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await loadMockPlaybackTrack(page, "Miles & Miles", 57, "AJ Vitanza");

  await page.getByRole("button", { name: "Playlists" }).click();
  await page.getByRole("button", { name: "New playlist" }).first().click();
  await page.getByLabel("Playlist name").fill("Searchable playlist");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await page.getByRole("button", { name: "Add songs" }).click();

  const dialog = page.getByRole("dialog", { name: "Add tracks to playlist" });
  const search = dialog.getByRole("searchbox", { name: "Search songs, artists, or albums" });
  await expect(search).toBeVisible();
  await search.fill("AJ Vitanza");
  const trackRow = dialog.locator(".qp-row");
  await expect(trackRow).toHaveCount(1);
  await expect(trackRow).toContainText("Miles & Miles");
  await search.fill("nothing matches this");
  await expect(dialog.getByText("No tracks match your search.")).toBeVisible();
  await search.fill("Playwright Test Album");
  await expect(trackRow).toHaveCount(1);
  await trackRow.click();
  await expect(trackRow).toHaveCount(0);
  await expect(page.locator(".toasts .toast").last()).toContainText(
    "Added “Miles & Miles” to the playlist.",
  );
});

test("track three-dots menu stays within the viewport", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic menu test uses the local mock backend.",
  );
  await page.setViewportSize({ width: 390, height: 640 });
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "menu-position", 58);
  await trackCard.getByRole("button", { name: "More options for menu-position" }).click();

  const menu = page.getByRole("menu", { name: "Options for menu-position" });
  await expect(menu).toBeVisible();
  const bounds = await menu.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return {
      left: rect.left,
      top: rect.top,
      right: rect.right,
      bottom: rect.bottom,
      width: window.innerWidth,
      height: window.innerHeight,
    };
  });
  expect(bounds.left).toBeGreaterThanOrEqual(0);
  expect(bounds.top).toBeGreaterThanOrEqual(0);
  expect(bounds.right).toBeLessThanOrEqual(bounds.width);
  expect(bounds.bottom).toBeLessThanOrEqual(bounds.height);
  await expect(menu.getByRole("menuitem", { name: "Remove from library" })).toBeVisible();
});

test("sleep timer can be scheduled and cancelled from the player", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic timer test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "sleep-timer", 59);
  await trackCard.click();

  const timerButton = page.getByRole("button", { name: "Sleep timer" });
  await expect(timerButton).toBeEnabled();
  await timerButton.click();
  const timerDialog = page.getByRole("dialog", { name: "Sleep timer" });
  await timerDialog.getByRole("button", { name: "10 minutes" }).click();
  await expect(timerButton).toHaveAttribute("aria-pressed", "true");

  await timerButton.click();
  await expect(timerDialog.getByText(/Time remaining:/)).toBeVisible();
  await timerDialog.getByRole("button", { name: "Turn off timer" }).click();
  await expect(timerButton).toHaveAttribute("aria-pressed", "false");

  await timerButton.click();
  await timerDialog.getByRole("button", { name: "At end of track" }).click();
  await expect(timerButton).toHaveAttribute("aria-pressed", "true");
  await page.locator("audio").evaluate((element) => {
    element.dispatchEvent(new Event("ended"));
  });
  await expect(timerButton).toHaveAttribute("aria-pressed", "false");
});

test("sleep timer is available from the mobile and tablet player menu", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic timer test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "mobile-sleep-timer", 60);
  await trackCard.click();

  for (const width of [768, 360]) {
    await page.setViewportSize({ width, height: width === 768 ? 1024 : 812 });
    await expect(page.locator("#nowbar .player-control-sleep-timer")).toBeHidden();
    await page.locator(".now-track-open").click();
    const player = page.getByRole("dialog", { name: "Now playing" });
    await player.getByRole("button", { name: "More options for mobile-sleep-timer" }).click();
    const menu = page.getByRole("menu", { name: "Options for mobile-sleep-timer" });
    await menu.getByRole("menuitem", { name: "Sleep timer" }).click();

    const timer = page.getByRole("dialog", { name: "Sleep timer" });
    await expect(timer).toBeVisible();
    await expect(timer).toHaveAttribute("aria-modal", "true");
    await timer.getByRole("button", { name: "10 minutes" }).click();
    await expect(timer).toHaveCount(0);

    await player.getByRole("button", { name: "More options for mobile-sleep-timer" }).click();
    await page.getByRole("menuitem", { name: "Sleep timer" }).click();
    await expect(timer.getByText(/Time remaining:/)).toBeVisible();
    await timer.getByRole("button", { name: "Turn off timer" }).click();
    await expect(timer).toHaveCount(0);
    await player.getByRole("button", { name: "Close player" }).click();
  }
});

test("login page loads its CSRF token from the JSON API", async ({ page }) => {
  await page.route("**/api/csrf", (route) =>
    route.fulfill({ json: { csrf_token: "playwright-csrf-token" } }),
  );
  const response = await page.goto("/login");
  const csp = response?.headers()["content-security-policy"] ?? "";
  expect(csp).toContain("script-src 'self' 'nonce-");
  expect(csp).not.toContain("Content-Security-Policy-Report-Only");
  expect(csp).not.toMatch(/script-src[^;]*'unsafe-inline'/);
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await expect(page.getByLabel("Username")).toBeVisible();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Log in" })).toBeEnabled({
    timeout: 30_000,
  });
});

test("Brazilian Portuguese can be selected and the language choice persists", async ({ page }) => {
  await page.goto("/login");

  const languageSelect = page.locator(".auth-language-select select");
  await languageSelect.selectOption("pt-BR");
  await expect(page.getByRole("heading", { name: "Que bom ter você de volta!" })).toBeVisible();
  await expect(page.getByLabel("Nome de usuário")).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "pt-BR");

  await languageSelect.selectOption("en");
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
});

test("French and Spanish are detected and can be selected", async ({ page }) => {
  await page.goto("/login");

  const languageSelect = page.locator(".auth-language-select select");
  await languageSelect.selectOption("fr");
  await expect(page.getByRole("heading", { name: "Bon retour" })).toBeVisible();
  await expect(page.getByLabel("Nom d’utilisateur")).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "fr");

  await languageSelect.selectOption("es");
  await expect(page.getByRole("heading", { name: "Qué bueno verte de nuevo" })).toBeVisible();
  await expect(page.getByLabel("Nombre de usuario")).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "es");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Qué bueno verte de nuevo" })).toBeVisible();
});

test("language changes translate legal pages, navigation, and document metadata", async ({ page }) => {
  await page.goto("/privacy");
  const languageSelect = page.locator(".site-footer-language select");

  await languageSelect.selectOption("fr");
  await expect(page.locator("html")).toHaveAttribute("lang", "fr");
  await expect(page).toHaveTitle("Politique de confidentialité | Vervfy");
  await expect(page.getByRole("heading", { name: "Qui exploite Vervfy" })).toBeVisible();
  await expect(page.getByText("Informations traitées par le service")).toBeVisible();
  await expect(page.getByText(/Les recherches facultatives de paroles sur LRCLIB/)).toBeVisible();
  await expect(
    page.getByText(
      "Ce document décrit l’implémentation actuelle et ne constitue pas une certification de conformité juridique.",
    ),
  ).toBeVisible();
  await expect(page.locator(".site-footer")).toContainText("Voir les crédits");

  await page.goto("/terms");
  await expect(page).toHaveTitle("Conditions générales | Vervfy");
  await expect(page.getByRole("heading", { name: "Votre musique et vos autres contenus" })).toBeVisible();
  await expect(page.getByText(/y compris la LGPD lorsqu’elle s’applique/)).toBeVisible();

  await page.locator(".site-footer-language select").selectOption("es");
  await expect(page).toHaveTitle("Términos y condiciones | Vervfy");
  await expect(page.getByRole("heading", { name: "Tu música y otros contenidos" })).toBeVisible();
  await expect(page.getByText(/Vervfy puede restringir o suspender una cuenta/)).toBeVisible();
  await expect(page.getByText(/incluida la LGPD cuando corresponda/)).toBeVisible();

  await page.goto("/credits");
  await expect(page).toHaveTitle("Créditos y fuentes de datos | Vervfy");
  await expect(page.getByRole("heading", { name: "Créditos y fuentes de datos" })).toBeVisible();
});

test("Spanish language selection persists across page loads", async ({ page }) => {
  await page.goto("/login");

  await page.locator(".auth-language-select select").selectOption("es");
  await expect(page.getByRole("heading", { name: "Qué bueno verte de nuevo" })).toBeVisible();
  await expect(page.getByLabel("Nombre de usuario")).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "es");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Qué bueno verte de nuevo" })).toBeVisible();
});

test("login displays JSON authentication errors", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("Username").fill("invalid-user");
  await page.getByLabel("Password", { exact: true }).fill("invalid-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.locator(".auth-error[role='alert']")).toHaveText(
    "Incorrect username or password",
  );
  await expect(page.getByLabel("Password", { exact: true })).toHaveAttribute("aria-invalid", "true");
  await expect(page.getByLabel("Password", { exact: true })).toBeFocused();
});

test("registration gives live password strength and byte-limit guidance", async ({ page }) => {
  await page.route("**/api/csrf", (route) => route.fulfill({ json: { csrf_token: "strength-ui-test" } }));
  await page.goto("/register");
  await expect(page.locator(".auth-submit")).toBeEnabled();
  const password = page.getByLabel("Password", { exact: true });
  const strength = page.locator("#password-strength");
  const lengthRule = strength.getByRole("listitem").filter({ hasText: "8 characters or more" });
  await expect(page.locator("#password-hint")).toHaveCount(0);

  await expect(lengthRule).toContainText("not met");
  await expect(page.getByRole("meter")).toHaveAttribute("aria-valuenow", "0");
  await password.fill("short");
  await expect(lengthRule).toContainText("not met");
  await expect(password).toHaveAttribute("aria-invalid", "true");

  await password.fill("r7!Kp2$vQ9#nL4@x");
  await expect(page.getByRole("meter")).toHaveAttribute("aria-valuetext", "Strong");
  await expect(lengthRule).not.toContainText("not met");
  await expect(password).toHaveAttribute("aria-invalid", "false");

  await password.fill("é".repeat(36));
  await expect(lengthRule).not.toContainText("not met");
  await expect(password).toHaveAttribute("aria-invalid", "false");

  await password.fill(`${"é".repeat(36)}a`);
  await expect(strength.getByRole("alert")).toHaveText(
    "Password must be 72 UTF-8 bytes or fewer. Remove some characters.",
  );
  await expect(password).toHaveAttribute("aria-invalid", "true");
});

test("tablet and mobile can open the full now-playing screen", async ({ page }) => {
  await page.goto("/login");
  await page.evaluate(() => localStorage.removeItem("vervfy:list-mode"));
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Your library is empty" })).toBeVisible();
  await page.locator('input[type="file"][accept^="audio/"]').first().setInputFiles({
    name: "responsive-player.wav",
    mimeType: "audio/wav",
    buffer: makeWav(),
  });

  const track = page.locator(".card").filter({ hasText: "responsive-player" });
  await expect(track).toBeVisible();
  const fallbackCover = track.locator(".card-art .generated-aura");
  await expect(fallbackCover).toBeVisible();
  await expect(fallbackCover.locator("text")).toHaveCount(0);
  await expect(fallbackCover.locator(".generated-aura-first")).toHaveCSS(
    "animation-name",
    "generatedAuraDrift",
  );
  await page.getByRole("button", { name: "List view" }).click();
  await expect(page.locator(".list .row")).toHaveCount(1);
  await page.reload();
  await expect(page.locator(".list .row")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "List view" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Grid view" }).click();
  await expect(track).toBeVisible();
  await track.click();
  const nowPlayingButton = page.locator(".now-track-open");
  await expect(nowPlayingButton).toBeVisible();
  const expectNowbarOnTop = async () => {
    const nowbar = page.locator("#nowbar");
    const isOnTop = await nowbar.evaluate((bar) => {
      const rect = bar.getBoundingClientRect();
      const topmostElement = document.elementFromPoint(
        rect.left + rect.width / 2,
        rect.top + rect.height / 2,
      );
      return topmostElement !== null && bar.contains(topmostElement);
    });
    expect(isOnTop).toBe(true);
  };

  for (const viewport of [
    { width: 360, height: 812 },
    { width: 768, height: 1024 },
  ]) {
    await page.setViewportSize(viewport);
    await nowPlayingButton.click();
    const player = page.getByRole("dialog", { name: "Now playing" });
    await expect(player).toBeVisible();
    await expect(player.getByRole("button", { name: "Close player" })).toBeFocused();
    await expect(player.locator(".mobile-player-art img, .mobile-player-art .generated-aura")).toBeVisible();
    await expect(player.locator(".mobile-player-context strong")).toHaveText("Library");
    const playerMenuButton = player.getByRole("button", { name: "More options for responsive-player" });
    await playerMenuButton.click();
    const playerMenu = page.getByRole("menu", { name: "Options for responsive-player" });
    await expect(playerMenu).toBeVisible();
    await expect(playerMenu.getByRole("menuitem", { name: "Edit track details" })).toBeVisible();
    await playerMenuButton.click();
    await expect(playerMenu).toHaveCount(0);
    await expect(playerMenuButton).toBeFocused();
    for (const label of ["Previous track", "Next track", "Shuffle", "Repeat: off", "Lyrics", "Queue"]) {
      await expect(player.getByRole("button", { name: label, exact: true })).toBeVisible();
    }
    await expect(player.getByRole("button", { name: /^(Play|Pause)$/ })).toBeVisible();
    await player.getByRole("button", { name: "Close player" }).click();
    await expect(player).toHaveCount(0);
    await expect(nowPlayingButton).toBeFocused();
    const playerRegions = await page.locator("#nowbar").evaluate((element) =>
      [".now-track", ".transport", ".now-extra"].map((selector) => {
        const rect = element.querySelector(selector)!.getBoundingClientRect();
        return { left: rect.left, right: rect.right };
      }),
    );
    expect(playerRegions[0].right).toBeLessThanOrEqual(playerRegions[1].left + 1);
    expect(playerRegions[1].right).toBeLessThanOrEqual(playerRegions[2].left + 1);
    if (viewport.width === 360) {
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
        ),
      ).toBe(false);
    }
  }

  await nowPlayingButton.click();
  await page
    .getByRole("dialog", { name: "Now playing" })
    .getByRole("button", { name: "More options for responsive-player" })
    .click();
  await page.getByRole("menuitem", { name: "Edit track details" }).click();
  const trackDetails = page.getByRole("dialog", { name: "Track details" });
  await expect(trackDetails).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Now playing" })).toHaveCount(0);
  await trackDetails.getByRole("button", { name: "Close" }).click();

  await page.getByRole("button", { name: "Artists" }).click();
  await expectNowbarOnTop();
  await nowPlayingButton.click();
  await expect(page.locator(".mobile-player-context strong")).toHaveText("Library");
  await page.getByRole("button", { name: "Close player" }).click();
  await page.getByRole("button", { name: "Library" }).click();

  await nowPlayingButton.click();
  const playerArtist = page.locator(".mobile-player-title-row .artist-link").first();
  const artistName = (await playerArtist.textContent())?.trim();
  expect(artistName).toBeTruthy();
  await playerArtist.click();
  await expect(page.locator(".artist-name")).toHaveText(artistName!);
  await expectNowbarOnTop();
  await page.getByRole("button", { name: "List view" }).click();
  const artistTrackRow = page.locator(".artist-page .list .row");
  await expect(artistTrackRow).toHaveCount(1);
  await artistTrackRow.getByRole("button", { name: "Add to queue" }).click();
  await expect(page.locator(".toasts .toast").last()).toContainText("Added “responsive-player” to the queue.");
  await artistTrackRow.getByRole("button", { name: "Favorite" }).click();
  await expect(artistTrackRow.getByRole("button", { name: "Remove favorite" })).toBeVisible();
  await artistTrackRow.getByRole("button", { name: "More options for responsive-player" }).click();
  const artistTrackMenu = page.getByRole("menu", { name: "Options for responsive-player" });
  await expect(artistTrackMenu.getByRole("menuitem", { name: "Play next" })).toBeVisible();
  await expect(artistTrackMenu.getByRole("menuitemcheckbox", { name: "Remove from liked songs" })).toBeVisible();
  await artistTrackMenu.getByRole("menuitem", { name: "Add to queue" }).click();
  await page.getByRole("button", { name: "Grid view" }).click();
  const artistAvatar = page.getByRole("img", { name: "Vervfy Test Artist" });
  await expect(page.locator(".artist-bio")).toHaveText(
    "Vervfy Test Artist is a verified test profile.",
  );
  await expect(page.locator(".artist-info")).toContainText("Genre: Pop");
  await expect(page.locator(".artist-info")).not.toContainText(/followers|fans/i);
  await expect(page.locator(".artist-info img")).toHaveCount(0);
  await expect(artistAvatar).toBeVisible();
  await expect(page.getByRole("link", { name: "Source: Wikipedia" })).toHaveAttribute(
    "href",
    "https://en.wikipedia.org/wiki/Vervfy_Test_Artist",
  );
  await expect(page.getByRole("link", { name: "CC BY-SA 4.0" })).toHaveAttribute(
    "href",
    "https://creativecommons.org/licenses/by-sa/4.0/",
  );
  await expect(page.locator(".artist-source")).toContainText("Shortened or adapted");

  await page.getByRole("button", { name: "Artists" }).click();
  const artistCardAvatar = page.locator(".artist-card-photo").first();
  await expect(artistCardAvatar).toBeVisible();
  await nowPlayingButton.click();
  await page.locator(".mobile-secondary").filter({ hasText: "Lyrics" }).click();
  const lyricsArtist = page.locator(".lyrics-meta .artist-link").first();
  await expect(lyricsArtist).toBeVisible();
  await lyricsArtist.click();
  await expect(page.locator(".artist-name")).toHaveText(artistName!);
});

test("public credits page keeps the nonce CSP and lists attribution", async ({ page }) => {
  const response = await page.goto("/credits");
  const csp = response?.headers()["content-security-policy"] ?? "";
  expect(csp).toContain("script-src 'self' 'nonce-");
  expect(csp).toContain("img-src 'self' data: blob:");
  expect(csp).toContain("media-src 'self' blob: https://*.supabase.co");
  expect(csp).toContain("https://*.theaudiodb.com");
  await expect(page.getByRole("heading", { name: "Credits and data sources" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Wikipedia" })).toBeVisible();
  await expect(page.getByRole("link", { name: "CC BY-SA 4.0" })).toHaveAttribute(
    "href",
    "https://creativecommons.org/licenses/by-sa/4.0/",
  );
  await expect(page.getByRole("link", { name: "LRCLIB" })).toHaveAttribute(
    "href",
    "https://lrclib.net/",
  );
  await expect(page.getByText(/Artist image URLs and IDs are supplied by TheAudioDB/)).toBeVisible();
  await expect(page.getByRole("link", { name: "TheAudioDB" }).first()).toHaveAttribute(
    "href",
    "https://www.theaudiodb.com/",
  );
});

test("development CSP supports React debugging and disables service worker caching", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This regression test requires the local development server.",
  );
  const response = await page.goto("/login");
  expect(response?.headers()["content-security-policy"]).toContain("'unsafe-eval'");
  await expect.poll(() =>
    page.evaluate(async () => {
      const registration = await navigator.serviceWorker.getRegistration();
      return !registration && !navigator.serviceWorker.controller;
    }),
  ).toBe(true);
});

test("library loading skeleton matches the desktop and mobile layouts", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic loading test uses the local mock backend.",
  );
  let releaseLibraryRequests: () => void = () => {};
  const libraryRequestGate = new Promise<void>((resolve) => {
    releaseLibraryRequests = resolve;
  });
  const delayLibraryRequest = async (route: Route) => {
    await libraryRequestGate;
    await route.continue();
  };
  await page.route("**/api/tracks", delayLibraryRequest);
  await page.route("**/api/library/state", delayLibraryRequest);
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);

  const loadingSkeleton = page.locator(".app-loading-skeleton");
  await expect(loadingSkeleton).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toBeVisible();
  await expect(page.locator('.rail[aria-hidden="true"]')).toHaveCount(0);
  await expect(loadingSkeleton).toHaveAttribute("aria-busy", "true");
  await expect(loadingSkeleton.locator(".app-skeleton-track-card")).toHaveCount(12);

  await page.evaluate(() => localStorage.setItem("vervfy:list-mode", "list"));
  await page.reload();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator(".app-skeleton-track-list .app-skeleton-list-row")).toHaveCount(8);
  await page.setViewportSize({ width: 360, height: 812 });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
  ).toBe(true);
  releaseLibraryRequests();
});

test("disabled LRCLIB lookup makes no external lyrics request", async ({ page }) => {
  let lrclibRequests = 0;
  await page.route("**/api/config", (route) =>
    route.fulfill({ json: { lyrics_provider_lrclib: false } }),
  );
  await page.route("**/api/lyrics/lrclib/**", (route) => {
    lrclibRequests += 1;
    return route.abort();
  });
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Your library is empty" })).toBeVisible();
  await page.locator('input[type="file"][accept^="audio/"]').first().setInputFiles({
    name: "lyrics-disabled.wav",
    mimeType: "audio/wav",
    buffer: makeWav(),
  });
  await expect(page.locator(".card").filter({ hasText: "lyrics-disabled" })).toBeVisible();
  await page.locator(".card").filter({ hasText: "lyrics-disabled" }).click();
  await page.setViewportSize({ width: 360, height: 812 });
  await page.locator(".now-track-open").click();
  const player = page.getByRole("dialog", { name: "Now playing" });
  const lyricsPreview = player.locator(".mobile-lyrics-preview");
  await expect(lyricsPreview).toContainText("Paste your own lyrics.");
  await lyricsPreview.click();
  const lyricsDialog = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyricsDialog.getByRole("heading", { name: "Lyrics lookup is disabled." })).toBeVisible();
  expect(lrclibRequests).toBe(0);
});

test("lyrics appear before a slow embedded-audio lookup finishes", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "Fast lyrics", 59, "AJ Vitanza");

  let releaseEmbeddedRequest: () => void = () => {};
  const embeddedRequestDelay = new Promise<void>((resolve) => {
    releaseEmbeddedRequest = resolve;
  });
  let embeddedRequestFinished = false;
  let resolveEmbeddedRequestStarted: () => void = () => {};
  const embeddedRequestStarted = new Promise<void>((resolve) => {
    resolveEmbeddedRequestStarted = resolve;
  });
  let releaseOnlineLookup: () => void = () => {};
  const onlineLookupDelay = new Promise<void>((resolve) => {
    releaseOnlineLookup = resolve;
  });
  await page.route("**/api/tracks/playwright-track-59/stream", async (route) => {
    if (route.request().headers().range !== "bytes=0-262143") {
      await route.continue();
      return;
    }
    resolveEmbeddedRequestStarted();
    await embeddedRequestDelay;
    embeddedRequestFinished = true;
    try {
      await route.fulfill({
        status: 206,
        headers: { "Content-Range": "bytes 0-9/10", "Accept-Ranges": "bytes" },
        body: Buffer.alloc(10),
      });
    } catch (error) {
      if (!route.request().failure()) throw error;
    }
  });
  await page.route("**/api/lyrics/lrclib/**", async (route) => {
    await onlineLookupDelay;
    if (new URL(route.request().url()).pathname.endsWith("/get")) {
      return route.fulfill({
        json: {
          trackName: "Fast lyrics",
          artistName: "AJ Vitanza",
          duration: 30,
          syncedLyrics: "[00:00.00]Immediate lyric line",
        },
      });
    }
    return route.fulfill({ json: [] });
  });

  await trackCard.click();
  await page.locator(".player-control-lyrics").click();
  const lyrics = page.getByRole("dialog", { name: "Lyrics" });
  await embeddedRequestStarted;
  await expect(lyrics.locator(".lyrics-skeleton")).toBeVisible();
  releaseOnlineLookup();
  await expect(lyrics.locator(".lyrics-line")).toHaveText("Immediate lyric line", {
    timeout: 2_000,
  });
  expect(embeddedRequestFinished).toBe(false);
  releaseEmbeddedRequest();
});

test("French lyrics screen can retry a temporary LRCLIB failure", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.evaluate(() => localStorage.setItem("vervfy:language", "fr"));
  const trackCard = await loadMockPlaybackTrack(page, "Miles & Miles", 56, "AJ Vitanza");

  const unavailableRoute = (route: Route) =>
    route.fulfill({ status: 503, body: "temporarily unavailable" });
  await page.route("**/api/lyrics/lrclib/**", unavailableRoute);
  await trackCard.click();
  await page.locator(".player-control-lyrics").click();

  const lyrics = page.getByRole("dialog", { name: "Paroles" });
  await expect(
    lyrics.getByRole("heading", { name: "Impossible de charger les paroles. Touchez pour réessayer." }),
  ).toBeVisible();
  await page.unroute("**/api/lyrics/lrclib/**", unavailableRoute);
  await page.route("**/api/lyrics/lrclib/**", (route) => {
    if (new URL(route.request().url()).pathname.endsWith("/get")) {
      return route.fulfill({
        json: {
          trackName: "Miles & Miles",
          artistName: "AJ Vitanza",
          duration: 30,
          syncedLyrics: "[00:00.00]Recovered lyric line",
        },
      });
    }
    return route.fulfill({ json: [] });
  });
  await lyrics.getByRole("button", { name: "Réessayer" }).click();
  await expect(lyrics.locator(".lyrics-line")).toHaveText("Recovered lyric line");
});

test("cached plain lyrics upgrade to an automatically synced copy", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const title = "Miles & Miles";
  const artist = "AJ Vitanza";
  const trackCard = await loadMockPlaybackTrack(page, title, 58, artist);
  await page.evaluate(() => {
    localStorage.setItem(
      "vervfy:lrclib:v4:playwright-track-58",
      JSON.stringify({
        savedAt: Date.now(),
        lyrics: { source: "online-plain", text: "Plain lyric line" },
      }),
    );
  });
  await page.route("**/api/lyrics/lrclib/**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/get")) {
      return route.fulfill({
        json: {
          trackName: title,
          artistName: artist,
          duration: 30,
          plainLyrics: "Plain lyric line",
        },
      });
    }
    return route.fulfill({
      json: [{
        trackName: title,
        artistName: artist,
        duration: 30,
        syncedLyrics: "[00:00.00]Automatically synced line",
      }],
    });
  });

  await trackCard.click();
  await page.locator(".player-control-lyrics").click();
  const lyrics = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyrics.locator(".lyrics-line")).toHaveText("Automatically synced line");
});

test("lyrics lookup rejects timestamps from a different-duration recording", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const title = "Duration mismatch";
  const artist = "AJ Vitanza";
  const trackCard = await loadMockPlaybackTrack(page, title, 61, artist);
  const mismatchedRecording = {
    trackName: title,
    artistName: artist,
    duration: 34,
    syncedLyrics: "[00:00.00]Incorrectly timed lyric line",
  };
  await page.route("**/api/lyrics/lrclib/**", (route) =>
    route.fulfill({
      json: new URL(route.request().url()).pathname.endsWith("/get")
        ? mismatchedRecording
        : [mismatchedRecording],
    }),
  );

  await trackCard.click();
  await page.locator(".player-control-lyrics").click();
  const lyrics = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyrics.getByRole("heading", { name: "No lyrics available" })).toBeVisible();
  await expect(lyrics.locator(".lyrics-line")).toHaveCount(0);
});

test("lyrics lookup rejects a synced match from a different album", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const title = "Album mismatch";
  const artist = "AJ Vitanza";
  const trackCard = await loadMockPlaybackTrack(page, title, 62, artist);
  const otherAlbum = {
    trackName: title,
    artistName: artist,
    albumName: "Different Album",
    duration: 30,
    syncedLyrics: "[00:00.00]Incorrect recording lyric line",
  };
  await page.route("**/api/lyrics/lrclib/**", (route) =>
    route.fulfill({
      json: new URL(route.request().url()).pathname.endsWith("/get")
        ? otherAlbum
        : [otherAlbum],
    }),
  );

  await trackCard.click();
  await page.locator(".player-control-lyrics").click();
  const lyrics = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyrics.getByRole("heading", { name: "No lyrics available" })).toBeVisible();
  await expect(lyrics.locator(".lyrics-line")).toHaveCount(0);
});

test("lyrics lookup rejects timestamps past the end of the track", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const title = "Out of range timestamp";
  const artist = "AJ Vitanza";
  const trackCard = await loadMockPlaybackTrack(page, title, 63, artist);
  const invalidTiming = {
    trackName: title,
    artistName: artist,
    albumName: "Playwright Test Album",
    duration: 30,
    syncedLyrics: "[00:34.00]Out of range lyric line",
  };
  await page.route("**/api/lyrics/lrclib/**", (route) =>
    route.fulfill({
      json: new URL(route.request().url()).pathname.endsWith("/get")
        ? invalidTiming
        : [invalidTiming],
    }),
  );

  await trackCard.click();
  await page.locator(".player-control-lyrics").click();
  const lyrics = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyrics.getByRole("heading", { name: "No lyrics available" })).toBeVisible();
  await expect(lyrics.locator(".lyrics-line")).toHaveCount(0);
});

test("known early LRCLIB lyrics are delayed by 1.8 seconds", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic lyrics test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);

  for (const [title, artist, trackNumber] of [
    ["Don't Let Me Down", "The Chainsmokers", 64],
    ["Just Keep Watching", "Tate McRae", 65],
  ] as const) {
    const trackCard = await loadMockPlaybackTrack(page, title, trackNumber, artist);
    await page.route("**/api/lyrics/lrclib/**", (route) =>
      route.fulfill({
        json: {
          trackName: title,
          artistName: artist,
          albumName: "Playwright Test Album",
          duration: 30,
          syncedLyrics: "[00:01.00]Test lyric line",
        },
      }),
    );

    await trackCard.click();
    await page.locator(".player-control-lyrics").click();
    const lyrics = page.getByRole("dialog", { name: "Lyrics" });
    const lyricLine = lyrics.locator(".lyrics-line").first();
    await expect(lyricLine).toHaveText("Test lyric line");
    await lyrics.getByRole("button", { name: "Pause", exact: true }).click();
    await expect
      .poll(() =>
        page.locator("audio").evaluate((element) => (element as HTMLAudioElement).paused),
      )
      .toBe(true);
    await lyricLine.click();
    // LRC stamp 1.0s + LRCLIB_SYNC_CORRECTIONS_MS 1800ms = 2.8s seek target.
    await expect
      .poll(() =>
        page.locator("audio").evaluate((element) => (element as HTMLAudioElement).currentTime),
      )
      .toBeCloseTo(2.8, 1);
    await page.getByRole("button", { name: "Close lyrics" }).click();
    await page.unroute("**/api/lyrics/lrclib/**");
  }
});

test("track cover can be changed and reverted in the library", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Your library is empty" })).toBeVisible();
  await page.locator('input[type="file"][accept^="audio/"]').first().setInputFiles({
    name: "cover-flow.wav",
    mimeType: "audio/wav",
    buffer: makeWav(),
  });
  const track = page.locator(".card").filter({ hasText: "cover-flow" });
  await expect(track).toBeVisible();
  await track.getByRole("button", { name: "More options for cover-flow" }).click();
  await page.getByRole("menuitem", { name: "Add cover" }).click();
  const coverInput = page.locator('input[type="file"][accept="image/jpeg,image/png,image/webp"]');
  await coverInput.setInputFiles({
    name: "cover.png",
    mimeType: "image/png",
    buffer: Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGMUCahgwAaYsIoOWgkAsMwA7Nwb4ScAAAAASUVORK5CYII=",
      "base64",
    ),
  });
  await expect(page.locator(".track-cover-preview")).toHaveAttribute("src", /^blob:/);
  await page.getByRole("button", { name: "Save cover" }).click();
  await expect(page.getByRole("dialog", { name: /Cover for/ })).toHaveCount(0);

  await track.getByRole("button", { name: "More options for cover-flow" }).click();
  await page.getByRole("menuitem", { name: "Change cover" }).click();
  await page.getByRole("button", { name: "Remove cover" }).click();
  await expect(page.getByRole("dialog", { name: /Cover for/ })).toHaveCount(0);
});

test("artist image editor previews and saves an uploaded photo", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This photo editor smoke test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Your library is empty" })).toBeVisible();
  await page.locator('input[type="file"][accept^="audio/"]').first().setInputFiles({
    name: "photo-smoke.wav",
    mimeType: "audio/wav",
    buffer: makeWav(),
  });
  await expect(page.locator(".card").filter({ hasText: "photo-smoke" })).toBeVisible();
  await page.locator('.rail-btn[data-view="artists"]').click();
  await page.getByRole("button", { name: "Open artist page: Vervfy Test Artist" }).click();
  await expect(page.getByRole("heading", { name: "Vervfy Test Artist" })).toBeVisible();
  await page.getByRole("button", { name: "Change image" }).click();
  const editor = page.getByRole("dialog", { name: /Photo for Vervfy Test Artist/ });
  await expect(editor).toBeVisible();
  await editor.locator('input[type="file"]').setInputFiles({
    name: "artist.png",
    mimeType: "image/png",
    buffer: Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGMUCahgwAaYsIoOWgkAsMwA7Nwb4ScAAAAASUVORK5CYII=",
      "base64",
    ),
  });
  await expect(editor.locator(".artist-photo-preview")).toHaveAttribute("src", /^blob:/);
  await editor.getByRole("button", { name: "Save photo" }).click();
  await expect(editor).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Remove photo" })).toBeVisible();
});

test("expanded mobile player shows playback-synced lyric lines", async ({ page }) => {
  const track = {
    id: "responsive-preview-track",
    title: "synced-preview",
    artist: "Strings & Hearts",
    album: "Playwright Test Album",
    duration: 6,
    has_cover: false,
    cover_source: "audiodb",
    cover_url: "https://r2.theaudiodb.com/cover.jpg",
    stream_url: "/api/tracks/responsive-preview-track/stream",
    custom_lyrics: null,
  };
  await page.route("**/api/tracks", (route) =>
    route.fulfill({ json: { tracks: [track] } }),
  );
  await page.route("**/api/tracks/responsive-preview-track/stream", (route) =>
    route.fulfill({ contentType: "audio/wav", body: makeWav() }),
  );
  let coverRequests = 0;
  await page.route("https://r2.theaudiodb.com/**", async (route) => {
    coverRequests += 1;
    if (coverRequests === 1) {
      await route.abort();
      return;
    }
    await route.fulfill({
      contentType: "image/png",
      body: Buffer.from(
        "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGMUCahgwAaYsIoOWgkAsMwA7Nwb4ScAAAAASUVORK5CYII=",
        "base64",
      ),
    });
  });
  let lrclibClientHeader = "";
  await page.route("**/api/lyrics/lrclib/get**", (route) => {
    lrclibClientHeader = route.request().headers()["lrclib-client"] ?? "";
    return route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        trackName: track.title,
        artistName: track.artist,
        albumName: track.album,
        // Duration must stay within the app's ±3s recording match window.
        duration: track.duration,
        syncedLyrics: "[00:00.00]First lyric line\n[00:02.00]Second lyric line",
        plainLyrics: "First lyric line\nSecond lyric line",
      }),
    });
  });
  await page.route("**/api/lyrics/lrclib/search**", (route) =>
    route.fulfill({
      contentType: "application/json",
      body: JSON.stringify([
        {
          trackName: track.title,
          artistName: track.artist,
          albumName: track.album,
          duration: track.duration,
          syncedLyrics: "[00:00.00]First lyric line\n[00:02.00]Second lyric line",
        },
      ]),
    }),
  );

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = page.locator(".card").filter({ hasText: track.title });
  await expect(trackCard).toBeVisible();
  await expect.poll(() => trackCard.locator("img").evaluate((image: HTMLImageElement) => image.naturalWidth))
    .toBeGreaterThan(0);
  expect(coverRequests).toBeGreaterThanOrEqual(2);
  await trackCard.click();
  await page.setViewportSize({ width: 360, height: 812 });
  await page.locator(".now-track-open").click();

  const player = page.getByRole("dialog", { name: "Now playing" });
  await expect(player).toBeVisible();
  await expect.poll(() => page.locator("audio").evaluate((audio: HTMLAudioElement) => audio.readyState))
    .toBeGreaterThan(0);
  await expect.poll(() => page.locator("audio").evaluate((audio: HTMLAudioElement) => audio.duration))
    .toBeGreaterThan(0);
  await page.locator("audio").evaluate((audio: HTMLAudioElement) => {
    audio.currentTime = 0;
  });
  const lyricsPreview = player.locator(".mobile-lyrics-preview");
  await expect(lyricsPreview.locator(".lyric-active")).toHaveText("First lyric line");
  await expect.poll(() => lrclibClientHeader).toBe(
    "Vervfy/1.0 (https://github.com/samvitorsilva/Vervfy)",
  );
  await page.locator("audio").evaluate(async (audio: HTMLAudioElement) => {
    if (audio.paused) await audio.play();
  });
  await expect.poll(() => page.locator("audio").evaluate((audio: HTMLAudioElement) => audio.currentTime))
    .toBeGreaterThan(2);
  await expect(lyricsPreview.locator(".lyric-active")).toHaveText("Second lyric line");
  await expect(lyricsPreview.getByText("Synced to playback")).toBeVisible();

  await lyricsPreview.click();
  const lyricsDialog = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyricsDialog).toBeVisible();
  await expect(lyricsDialog.locator(".lyrics-meta .artist-link")).toHaveCount(1);
  await expect(lyricsDialog.locator(".lyrics-meta .artist-link")).toHaveText("Strings & Hearts");
  await expect(lyricsDialog).toContainText("Second lyric line");
  const phoneTrackCard = lyricsDialog.locator(".lyrics-side");
  const phoneCoverArt = lyricsDialog.locator(".lyrics-art");
  await expect.poll(() => phoneTrackCard.evaluate((element) => getComputedStyle(element).padding)).toBe("12px");
  const phoneCoverBounds = await phoneCoverArt.boundingBox();
  expect(phoneCoverBounds?.width).toBeCloseTo(72, 0);
  expect(phoneCoverBounds?.height).toBeCloseTo(72, 0);
  const viewport = lyricsDialog.locator(".lyrics-viewport");
  const paneBounds = await viewport.boundingBox();
  const playerBounds = await lyricsDialog.locator(".lyrics-player").boundingBox();
  expect(paneBounds!.height).toBeGreaterThan(100);
  expect(paneBounds!.y).toBeGreaterThan(phoneCoverBounds!.y + phoneCoverBounds!.height);
  expect(paneBounds!.y + paneBounds!.height).toBeLessThanOrEqual(playerBounds!.y);
  await viewport.hover();
  const beforeScroll = await viewport.evaluate((element) => element.scrollTop);
  await page.mouse.wheel(0, -500);
  await expect.poll(() => viewport.evaluate((element) => element.scrollTop)).toBeLessThan(beforeScroll);
  await page.setViewportSize({ width: 768, height: 1024 });
  const trackCardBounds = await lyricsDialog.locator(".lyrics-side").boundingBox();
  const lyricsPlayerBounds = await lyricsDialog.locator(".lyrics-player").boundingBox();
  expect(trackCardBounds?.width).toBeLessThan(260);
  expect(lyricsPlayerBounds?.height).toBeLessThan(100);
  await page.keyboard.press("Escape");
  await expect(lyricsDialog).toHaveCount(0);
  const nowbar = page.locator("#nowbar");
  const nowbarBounds = await nowbar.boundingBox();
  const transportBounds = await nowbar.locator(".transport").boundingBox();
  expect(nowbarBounds).not.toBeNull();
  expect(transportBounds).not.toBeNull();
  expect(
    Math.abs(
      nowbarBounds!.x + nowbarBounds!.width / 2 -
        (transportBounds!.x + transportBounds!.width / 2),
    ),
  ).toBeLessThan(1);
});

test("listening recap visualizes recorded play counts accessibly", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This recap regression test uses the local mock backend.",
  );
  const tracks = [
    {
      id: "recap-top-track",
      title: "Most played",
      artist: "Recap artist",
      album: "Recap album",
      duration: 30,
      has_cover: true,
      cover_source: "embedded",
      cover_url: "/api/tracks/recap-top-track/cover",
      stream_url: "/api/tracks/recap-top-track/stream",
      custom_lyrics: null,
    },
    {
      id: "recap-next-track",
      title: "Next played",
      artist: "Other recap artist",
      album: "Recap album",
      duration: 30,
      has_cover: false,
      cover_source: "placeholder",
      cover_url: "/api/tracks/recap-next-track/cover",
      stream_url: "/api/tracks/recap-next-track/stream",
      custom_lyrics: null,
    },
  ];
  const period = {
    playCount: 12,
    listenedSeconds: 3660,
    topTracks: [
      { trackId: "recap-top-track", playCount: 8 },
      { trackId: "recap-next-track", playCount: 4 },
    ],
    topArtists: [
      { artist: "Recap artist", playCount: 8 },
      { artist: "Other recap artist", playCount: 4 },
    ],
  };
  const lastPlayedAt: Record<string, number> = {};
  let listeningSummaryRequests = 0;
  let omitPreviousMonth = false;
  await page.route("**/api/tracks", (route) =>
    route.fulfill({ json: { tracks } }),
  );
  await page.route("**/api/library/listening", (route) => {
    listeningSummaryRequests += 1;
    return route.fulfill({
      json: {
        lastPlayedAt,
        month: period,
        ...(omitPreviousMonth ? {} : { previousMonth: period }),
        year: period,
        monthStart: Date.UTC(2026, 9, 1) / 1000,
        yearLabel: "2026",
        asOf: Date.UTC(2026, 9, 30) / 1000,
      },
    });
  });

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator(".card").filter({ hasText: "Most played" })).toBeVisible();
  await expect.poll(() => listeningSummaryRequests).toBeGreaterThan(0);
  await expect(
    page.getByRole("status").filter({ hasText: "Your monthly recap is ready." }),
  ).toContainText("Your monthly recap is ready.");
  for (const width of [390, 980, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(page.getByRole("button", { name: "View recap" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
      true,
    );
  }
  const recapNav = page.getByRole("button", { name: "Recap", exact: true });
  await recapNav.focus();
  expect(
    await recapNav.evaluate((element) =>
      getComputedStyle(element, "::after").content,
    ),
  ).toBe('"Recap"');
  await recapNav.click();
  await expect(recapNav).toHaveAttribute("aria-current", "page");
  await expect(page.getByRole("heading", { name: "September 2026" })).toBeVisible();
  await page.getByRole("button", { name: "Library", exact: true }).click();
  await page.getByRole("button", { name: "View recap" }).click();
  await expect(recapNav).toHaveAttribute("aria-current", "page");
  await expect(page.getByRole("heading", { name: "September 2026" })).toBeVisible();

  const recapTracks = page.locator(".recap-periods .recap-period:first-child .recap-track");
  await expect(page.getByRole("heading", { name: "Top 2 tracks" })).toHaveCount(2);
  await expect(page.getByRole("heading", { name: "Top artists" })).toHaveCount(2);
  await expect(recapTracks).toHaveCount(2);
  await expect(
    page.locator(".wrapped-stat-grid article").first().locator("strong"),
  ).toHaveText("61");
  await expect(page.locator(".recap-periods .recap-period:nth-child(2) .recap-track")).toHaveCount(2);
  await expect(recapTracks.first()).toHaveAccessibleName("Play Most played, 8 plays");
  await expect(recapTracks.nth(1)).toHaveAccessibleName("Play Next played, 4 plays");
  await expect(recapTracks.nth(0).locator(".recap-play-bar > span")).toHaveAttribute(
    "style",
    "width: 100%;",
  );
  await expect(recapTracks.nth(1).locator(".recap-play-bar > span")).toHaveAttribute(
    "style",
    "width: 50%;",
  );
  const recapArtists = page
    .locator(".recap-periods .recap-period:first-child")
    .getByRole("list", { name: "Top artists" });
  await expect(recapArtists.getByRole("listitem")).toHaveCount(2);
  await expect(recapArtists.getByRole("listitem").first()).toContainText("8 plays");
  await expect(recapArtists.locator(".recap-artist-avatar")).toHaveCount(2);
  await expect(recapArtists.locator(".recap-artist-cover")).toHaveCount(1);
  await expect(recapArtists.locator(".recap-play-bar")).toHaveCount(0);
  const rediscoverButton = page.getByRole("button", {
    name: "Create Rediscover playlist",
  });
  await expect(rediscoverButton).toBeDisabled();
  await expect(page.locator("#recap-rediscover-disabled-reason")).toContainText(
    "No songs have a recorded listen older than 30 days yet.",
  );
  await expect(rediscoverButton).toHaveAttribute(
    "aria-describedby",
    "recap-rediscover-disabled-reason",
  );
  for (const width of [390, 980, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(recapTracks.first().locator(".recap-play-bar")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
      true,
    );
    const recapBounds = await page.locator(".recap-page").boundingBox();
    expect(recapBounds).not.toBeNull();
    expect(recapBounds!.width).toBeLessThanOrEqual(1140);
    if (width === 1440) {
      expect(recapBounds!.width).toBeGreaterThanOrEqual(1100);
    }
  }
  lastPlayedAt["recap-top-track"] = Date.UTC(2026, 8, 1) / 1000;
  await page.reload();
  await expect(page.locator(".card").filter({ hasText: "Most played" })).toBeVisible();
  await page.getByRole("button", { name: "Recap", exact: true }).click();
  await expect(page.getByRole("button", { name: "Recap", exact: true })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(
    page.getByRole("button", { name: "Create Rediscover playlist" }),
  ).toBeEnabled();
  await expect(page.locator("#recap-rediscover-disabled-reason")).toHaveCount(0);

  omitPreviousMonth = true;
  await page.reload();
  await page.getByRole("button", { name: "Recap", exact: true }).click();
  await expect(page.locator(".recap-periods .recap-period")).toHaveCount(2);
});

test("mobile player menu opens MusicBrainz cover art information", async ({ page }) => {
  const track = {
    id: "mobile-cover-info-track",
    title: "mobile-cover-info",
    artist: "Vervfy Test Artist",
    album: "Playwright Test Album",
    duration: 6,
    has_cover: false,
    cover_source: "musicbrainz",
    cover_url: "",
    stream_url: "/api/tracks/mobile-cover-info-track/stream",
    custom_lyrics: null,
  };
  await page.route("**/api/tracks", (route) =>
    route.fulfill({ json: { tracks: [track] } }),
  );
  await page.route("**/api/tracks/mobile-cover-info-track/stream", (route) =>
    route.fulfill({ contentType: "audio/wav", body: makeWav() }),
  );

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);

  const trackCard = page.locator(".card").filter({ hasText: track.title });
  await expect(trackCard).toBeVisible();
  await trackCard.click();
  await page.setViewportSize({ width: 360, height: 812 });
  await page.locator(".now-track-open").click();

  const player = page.getByRole("dialog", { name: "Now playing" });
  await expect(player).toBeVisible();
  await player.getByRole("button", { name: `More options for ${track.title}` }).click();
  const menu = page.getByRole("menu", { name: `Options for ${track.title}` });
  await menu.getByRole("menuitem", { name: "Cover art info" }).click();

  const coverInfo = page.getByRole("dialog", { name: "Cover art information" });
  await expect(coverInfo).toBeVisible();
  await expect(coverInfo.getByRole("link", { name: "Cover Art Archive" })).toHaveAttribute(
    "href",
    "https://coverartarchive.org/",
  );
  await coverInfo.getByRole("button", { name: "Close cover art information" }).click();
  await expect(
    player.getByRole("button", { name: `More options for ${track.title}` }),
  ).toBeFocused();
});

test("opening the library with an expired session shows the public landing page", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("link", { name: "Create account" }).first()).toBeVisible();
  await expect(page.getByRole("link", { name: "Log in" }).first()).toBeVisible();
});

test("service worker serves the offline fallback without caching backend APIs", async ({
  page,
  context,
}) => {
  await page.goto("/login");
  // Development unregisters the SW (see service-worker-registration.tsx).
  // Register the same production script here so this test validates sw.js
  // offline fallback and API exclusion against the local Playwright server.
  await page.evaluate(async () => {
    const registration = await navigator.serviceWorker.register("/sw.js", {
      scope: "/",
      updateViaCache: "none",
    });
    await registration.update();
    await navigator.serviceWorker.ready;
  });
  await expect
    .poll(() =>
      page.evaluate(() => navigator.serviceWorker.controller !== null),
    )
    .toBe(true);
  await expect
    .poll(() =>
      page.evaluate(async () => (await fetch("/api/csrf")).status),
    { timeout: 10_000 },
    )
    .toBe(200);

  await context.setOffline(true);
  const offlineApiResult = await page.evaluate(async () => {
    try {
      return (await fetch("/api/csrf")).status;
    } catch {
      return null;
    }
  });
  expect(offlineApiResult).toBeNull();
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "You’re offline" })).toBeVisible();
});

test("mobile navigation and keyboard shortcuts remain usable", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This interaction test uses the local mock backend.",
  );

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.setViewportSize({ width: 360, height: 812 });

  const navigation = page.getByRole("navigation", { name: "Main navigation" });
  await expect(navigation).toBeVisible();
  await expect(page.getByRole("heading", { name: "Your library is empty" })).toBeVisible();
  await page.getByRole("button", { name: "Open account" }).click();
  const accountAction = page.locator(".account-view .btn").first();
  await expect(accountAction).toBeVisible();
  await expect
    .poll(() => accountAction.evaluate((button) => button.getBoundingClientRect().height))
    .toBeGreaterThanOrEqual(48);
  await navigation.locator('[data-view="library"]').click();
  // Mobile hides Account (opened from the topbar avatar); Library, Offline,
  // Playlists, Recap, Artists, and Favorites remain visible.
  await expect(navigation.locator("[data-view]:visible")).toHaveCount(6);
  await expect(navigation.locator('[data-view="account"]')).toBeHidden();
  const searchBounds = await page.locator(".search-wrap").evaluate((element) => {
    const input = element.querySelector("input")!.getBoundingClientRect();
    const shortcut = element.querySelector(".kbd")!.getBoundingClientRect();
    const bounds = element.getBoundingClientRect();
    return { inputRight: input.right, shortcutLeft: shortcut.left, shortcutRight: shortcut.right, right: bounds.right };
  });
  expect(searchBounds.inputRight).toBeLessThanOrEqual(searchBounds.shortcutLeft);
  expect(searchBounds.shortcutRight).toBeLessThanOrEqual(searchBounds.right);
  await expect(navigation.locator('[data-view="library"]')).toHaveAttribute(
    "aria-current",
    "page",
  );
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
  ).toBe(true);

  await navigation.locator('[data-view="library"]').focus();
  await page.keyboard.press("Shift+/");
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toHaveCount(1);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toHaveCount(0);

  await navigation.getByRole("button", { name: "Favorites" }).click();
  await expect(navigation.locator('[data-view="favorites"]')).toHaveAttribute(
    "aria-current",
    "page",
  );

  await navigation.getByRole("button", { name: "Playlists" }).click();
  await page.getByRole("button", { name: "New playlist" }).first().click();
  const playlistName = `Mobile playlist ${Date.now()}`;
  const playlistNameInput = page.getByLabel("Playlist name");
  await expect(playlistNameInput).toBeFocused();
  await playlistNameInput.fill(playlistName);
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.locator(".view-title")).toContainText(playlistName);
  await expect(page.getByRole("heading", { name: "This playlist is empty" })).toBeVisible();
  await page.getByRole("button", { name: "All playlists" }).click();
  await expect(page.getByRole("button", { name: `Open playlist ${playlistName}` })).toBeVisible();
  await page.getByRole("textbox", { name: "Search playlists" }).fill("missing playlist");
  await expect(page.getByRole("heading", { name: "No playlists found" })).toBeVisible();
  await page.getByRole("button", { name: "Clear search" }).click();
  await page.getByRole("button", { name: `Open playlist ${playlistName}` }).click();
  const horizontalOverflow = await page.evaluate(() => ({
    viewportWidth: window.innerWidth,
    documentWidth: document.documentElement.scrollWidth,
    elements: [...document.querySelectorAll<HTMLElement>("body *")]
      .map((element) => ({
        tag: element.tagName,
        className: element.className,
        left: Math.round(element.getBoundingClientRect().left),
        right: Math.round(element.getBoundingClientRect().right),
        width: Math.round(element.getBoundingClientRect().width),
      }))
      .filter((element) => element.right > window.innerWidth + 1 || element.left < -1)
      .slice(0, 10),
  }));
  expect(horizontalOverflow.documentWidth, JSON.stringify(horizontalOverflow)).toBeLessThanOrEqual(
    horizontalOverflow.viewportWidth,
  );
});

test("liquid glass stays translucent and limits active surfaces", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This interaction test uses the local mock backend.",
  );

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toBeVisible();
  await expect(page.locator(".rail.glass")).toBeVisible();
  await expect
    .poll(() =>
      page.locator(".rail.glass").evaluate((element) => getComputedStyle(element).backgroundColor),
    )
    .toBe("rgba(15, 18, 28, 0.3)");

  const glassState = await page.evaluate(() => {
    const rail = document.querySelector<HTMLElement>(".rail.glass");
    if (!rail) return null;
    const computed = getComputedStyle(rail);
    const filterUrl = rail.style.getPropertyValue("--glass-filter-url");
    const filterId = filterUrl.match(/#([^)]+)/)?.[1];
    const mapSource = filterId
      ? document.querySelector<SVGImageElement>(`#${CSS.escape(filterId)} feImage`)?.getAttribute("href")
      : null;
    return {
      background: computed.backgroundColor,
      backdropFilter: computed.backdropFilter,
      boxShadow: computed.boxShadow,
      glassCount: document.querySelectorAll(".glass").length,
      refract: rail.classList.contains("refract"),
      chromium: "chrome" in window,
      supportsRefraction: CSS.supports(
        "backdrop-filter",
        "blur(3px) url(#lg) saturate(170%)",
      ),
      mapSource,
    };
  });

  expect(glassState).not.toBeNull();
  expect(glassState?.background).toBe("rgba(15, 18, 28, 0.3)");
  expect(glassState?.backdropFilter).toMatch(/blur\((18|3)px\)/);
  expect(glassState?.boxShadow).toContain("inset");
  expect(glassState?.glassCount).toBeLessThanOrEqual(4);
  if (glassState?.chromium && glassState.supportsRefraction) {
    expect(glassState.refract).toBe(true);
    expect(glassState.mapSource).toMatch(/^data:image\/svg\+xml/);
  } else {
    expect(glassState?.refract).toBe(false);
  }

  await page.getByRole("button", { name: "Playlists" }).click();
  await page.getByRole("button", { name: "New playlist" }).first().click();
  await expect(page.getByRole("dialog", { name: "New playlist" })).toBeVisible();
  await expect(page.locator(".queue-picker-card.glass")).toBeVisible();
  await expect(page.locator(".queue-picker-card.glass")).toHaveCSS(
    "background-color",
    "rgba(18, 20, 31, 0.2)",
  );
  await expect(page.locator(".queue-picker-card.glass")).toHaveCSS(
    "border-top-color",
    "rgba(255, 255, 255, 0.22)",
  );
  await expect
    .poll(() =>
      page.locator(".queue-picker-card.glass").evaluate((element) => getComputedStyle(element).boxShadow),
    )
    .toContain("rgba(255, 255, 255, 0.48)");
  await expect(page.getByRole("dialog", { name: "New playlist" })).toHaveCSS(
    "backdrop-filter",
    /blur\(12px\)/,
  );
  await expect
    .poll(() => page.locator(".glass").count())
    .toBeLessThanOrEqual(4);
});

test("Shift+ArrowRight advances via the playNext keyboard binding", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [firstTrack] = await loadMockPlaybackQueue(
    page,
    ["keyboard-first", "keyboard-second"],
    90,
  );
  await firstTrack.click();
  await expect(page.locator(".now-title")).toHaveText("keyboard-first");
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );
  // Regression: the keydown effect must list playNext in its dependency array
  // so Shift+ArrowRight keeps calling the live controller binding.
  await page.keyboard.press("Shift+ArrowRight");
  await expect(page.locator(".now-title")).toHaveText("keyboard-second");
});

test("hidden-document track completion advances exactly once", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [firstTrack] = await loadMockPlaybackQueue(
    page,
    ["background-first", "background-second", "background-third"],
    70,
  );
  await firstTrack.click();
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );

  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "hidden",
    });
  });
  await page.locator("audio").evaluate((element) => {
    element.dispatchEvent(new Event("ended"));
    element.dispatchEvent(new Event("ended"));
  });
  await expect(page.locator(".now-title")).toHaveText("background-second");
});

test("queue skips an automatically selected track after bounded load failures", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [firstTrack] = await loadMockPlaybackQueue(
    page,
    ["auto-good", "auto-unavailable", "auto-recovered"],
    80,
  );
  await firstTrack.click();
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );
  let failedRequests = 0;
  await page.route("**/api/tracks/*/stream", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (
      path === "/api/tracks/playwright-track-81/stream" &&
      failedRequests < 4
    ) {
      failedRequests += 1;
      await route.fulfill({ status: 503, body: "temporary media failure" });
      return;
    }
    await route.fulfill({ contentType: "audio/wav", body: makeWav() });
  });
  await page.locator("audio").evaluate((element) =>
    element.dispatchEvent(new Event("ended")),
  );
  await expect(page.locator(".now-title")).toHaveText("auto-recovered");
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );
  expect(failedRequests).toBeGreaterThan(0);
  expect(failedRequests).toBeLessThanOrEqual(4);
});

test("repeat-one repeats and repeat-all wraps the queue", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [firstTrack] = await loadMockPlaybackQueue(
    page,
    ["repeat-first", "repeat-second"],
    73,
  );
  await firstTrack.click();
  const repeatButton = page.locator("#nowbar button[aria-label^='Repeat:']");
  await repeatButton.click();
  await repeatButton.click();
  await expect(repeatButton).toHaveAttribute("aria-label", "Repeat: one");

  const audio = page.locator("audio");
  await audio.evaluate((element) => element.dispatchEvent(new Event("ended")));
  await expect(page.locator(".now-title")).toHaveText("repeat-first");
  await audio.evaluate((element) => element.dispatchEvent(new Event("playing")));

  await repeatButton.click();
  await repeatButton.click();
  await expect(repeatButton).toHaveAttribute("aria-label", "Repeat: all");
  await audio.evaluate((element) => element.dispatchEvent(new Event("ended")));
  await expect(page.locator(".now-title")).toHaveText("repeat-second");
  await audio.evaluate((element) => element.dispatchEvent(new Event("ended")));
  await expect(page.locator(".now-title")).toHaveText("repeat-first");
});

test("shuffle advances to another queued track", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [firstTrack] = await loadMockPlaybackQueue(
    page,
    ["shuffle-first", "shuffle-second", "shuffle-third"],
    75,
  );
  await page.locator("#nowbar button[aria-label='Shuffle']").evaluate(
    (element) => (element as HTMLButtonElement).click(),
  );
  await firstTrack.click();
  await page.locator("audio").evaluate((element) =>
    element.dispatchEvent(new Event("ended")),
  );
  await expect(page.locator(".now-title")).not.toHaveText("shuffle-first");
});

test("root audio element persists across player updates", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [track] = await loadMockPlaybackQueue(
    page,
    ["persistent-audio"],
    78,
  );
  await track.click();
  await page.locator("audio").evaluate((element) => {
    (window as Window & { __playerAudio?: HTMLAudioElement }).__playerAudio =
      element as HTMLAudioElement;
  });
  await page.getByRole("button", { name: "List view" }).click();
  await expect(page.locator(".list .row")).toBeVisible();
  const sameAudioElement = await page.locator("audio").evaluate(
    (element) =>
      (window as Window & { __playerAudio?: HTMLAudioElement }).__playerAudio ===
      element,
  );
  expect(sameAudioElement).toBe(true);
});

test("playback controller survives LibraryApp route unmount and remount", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [firstTrack] = await loadMockPlaybackQueue(
    page,
    ["route-first", "route-second"],
    89,
    "musicbrainz",
  );
  await firstTrack.click();
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );

  await page.getByRole("button", { name: "Cover art info" }).click();
  await page.getByRole("link", { name: /View all credits/ }).click();
  await expect(page).toHaveURL(/\/credits$/);
  await expect(
    page.getByRole("heading", { name: "Credits and data sources" }),
  ).toBeVisible();

  const audio = page.locator("audio");
  await audio.evaluate((element) => element.dispatchEvent(new Event("ended")));
  await expect
    .poll(() =>
      audio.evaluate((element) => (element as HTMLAudioElement).src),
    )
    .toContain("playwright-track-90");

  await page.getByRole("link", { name: /Back to Vervfy/ }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator(".now-title")).toHaveText("route-second");
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );
});

test("playback resumes after a hidden-page pause and visibility restoration", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [track] = await loadMockPlaybackQueue(
    page,
    ["visibility-resume"],
    79,
  );
  await track.click();
  const audio = page.locator("audio");
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );
  const positionBeforePause = await audio.evaluate(
    (element) => (element as HTMLAudioElement).currentTime,
  );
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "hidden",
    });
  });
  await audio.evaluate((element) => (element as HTMLAudioElement).pause());
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "visible",
    });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect(page.locator("#nowbar")).toHaveAttribute(
    "data-playback-status",
    "playing",
  );
  await expect
    .poll(() =>
      audio.evaluate((element) => (element as HTMLAudioElement).currentTime),
    )
    .toBeGreaterThan(positionBeforePause);
});

test("playback refreshes an expired signed Storage URL once", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);

  await page.request.post(`${mockBackend}/__test/expire-next-media`);
  const trackCard = await loadMockPlaybackTrack(page, "expired-url", 51);

  let expiredSignedUrlResponses = 0;
  let streamRedirects = 0;
  let signedStorageUrl: string | null = null;
  page.on("response", (response) => {
    if (
      response.url().includes("/storage/v1/object/sign/songs/") &&
      response.status() === 403
    ) {
      expiredSignedUrlResponses += 1;
    }
    if (/\/api\/tracks\/playwright-track-\d+\/stream$/.test(response.url())) {
      streamRedirects += 1;
      if (response.status() === 302) {
        signedStorageUrl = response.headers().location ?? null;
      }
    }
  });

  await trackCard.click();
  const audio = page.locator("audio");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0);
  await expect(page.locator("#nowbar")).toHaveAttribute("data-playback-status", "playing");
  if (!signedStorageUrl) {
    throw new Error("The stream endpoint did not return a signed Storage URL.");
  }
  const rangedResponse = await page.evaluate(async (url) => {
    const response = await fetch(url, {
      headers: { Range: "bytes=0-1" },
      cache: "no-store",
    });
    return {
      status: response.status,
      contentRange: response.headers.get("Content-Range"),
    };
  }, signedStorageUrl);
  expect(rangedResponse.status).toBe(206);
  expect(rangedResponse.contentRange).toMatch(/^bytes 0-1\//);
  expect(expiredSignedUrlResponses).toBeGreaterThan(0);
  expect(streamRedirects).toBe(2);
});

test("playback recovers from a transient media request failure without changing tracks", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "transient-network", 52);
  await page.request.post(`${mockBackend}/__test/fail-media`, {
    data: { count: 1 },
  });

  let streamRedirects = 0;
  page.on("response", (response) => {
    if (/\/api\/tracks\/playwright-track-\d+\/stream$/.test(response.url())) {
      streamRedirects += 1;
    }
  });

  const failedMediaResponse = page.waitForResponse(
    (response) =>
      response.url().includes("/storage/v1/object/sign/songs/") &&
      response.status() === 503,
  );
  await trackCard.click();
  expect((await failedMediaResponse).status()).toBe(503);
  const audio = page.locator("audio");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0);
  await expect(page.locator("#nowbar")).toHaveAttribute("data-playback-status", "playing");
  await expect(page.locator(".now-title")).toHaveText("transient-network");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(1);
  const positionBeforeRetry = await audio.evaluate((element) => {
    const audioElement = element as HTMLAudioElement;
    const position = audioElement.currentTime;
    Object.defineProperty(audioElement, "error", {
      configurable: true,
      value: { code: MediaError.MEDIA_ERR_NETWORK, message: "Injected network interruption" },
    });
    audioElement.dispatchEvent(new Event("error"));
    Object.defineProperty(audioElement, "error", { configurable: true, value: null });
    return position;
  });
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(positionBeforeRetry);
  await expect(page.locator("#nowbar")).toHaveAttribute("data-playback-status", "playing");
  expect(streamRedirects).toBeLessThanOrEqual(2);
});

test("playback reloads a stalled media resource and resumes at its previous position", async ({
  page,
}) => {
  test.setTimeout(20_000);
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const [track] = await loadMockPlaybackQueue(page, ["stalled-resource"], 54);
  await track.click();
  const audio = page.locator("audio");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(1);

  const positionBeforeStall = await audio.evaluate((element) => {
    const media = element as HTMLAudioElement;
    media.dataset.reloadCount = "0";
    media.addEventListener("loadstart", () => {
      media.dataset.reloadCount = String(Number(media.dataset.reloadCount) + 1);
      if (Object.prototype.hasOwnProperty.call(media, "currentTime")) {
        Reflect.deleteProperty(media, "currentTime");
      }
    });
    const position = media.currentTime;
    Object.defineProperty(media, "currentTime", {
      configurable: true,
      get: () => position,
      set: () => undefined,
    });
    media.dispatchEvent(new Event("stalled"));
    return position;
  });

  await expect
    .poll(() => audio.evaluate((element) => Number((element as HTMLAudioElement).dataset.reloadCount)))
    .toBeGreaterThan(0);
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(positionBeforeStall);
  await expect(page.locator("#nowbar")).toHaveAttribute("data-playback-status", "playing");
  await expect(page.locator(".now-title")).toHaveText("stalled-resource");
});

test("playback stops after bounded retries on a permanent media error", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "unsupported-audio", 53);

  let streamRedirects = 0;
  page.on("response", (response) => {
    if (/\/api\/tracks\/playwright-track-\d+\/stream$/.test(response.url())) {
      streamRedirects += 1;
    }
  });
  await trackCard.click();
  await expect
    .poll(() => page.locator("audio").evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0);
  await page.locator("audio").evaluate((element) => {
    const audio = element as HTMLAudioElement;
    Object.defineProperty(audio, "error", {
      configurable: true,
      value: { code: MediaError.MEDIA_ERR_DECODE, message: "Injected decode failure" },
    });
    audio.dispatchEvent(new Event("error"));
    Object.defineProperty(audio, "error", { configurable: true, value: null });
    audio.pause();
  });
  await expect(page.locator("#nowbar")).toHaveAttribute("data-playback-status", "failed");
  await expect(page.locator(".toasts .toast").last()).toContainText("could not be played");
  expect(streamRedirects).toBe(1);
  await expect(page.locator(".tbtn-play")).toHaveAttribute("aria-busy", "false");
});

test("playback gives up after its bounded network retries", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  const trackCard = await loadMockPlaybackTrack(page, "unavailable-network", 54);
  await page.request.post(`${mockBackend}/__test/fail-media`, {
    data: { count: 10 },
  });

  let mediaRequests = 0;
  let streamRedirects = 0;
  page.on("response", (response) => {
    if (/\/api\/tracks\/playwright-track-\d+\/stream$/.test(response.url())) {
      streamRedirects += 1;
    }
  });
  page.on("response", (response) => {
    if (
      response.url().includes("/storage/v1/object/sign/songs/") &&
      response.status() === 503
    ) {
      mediaRequests += 1;
    }
  });
  await trackCard.click();
  await expect(page.locator("#nowbar")).toHaveAttribute("data-playback-status", "failed");
  await expect(page.locator(".toasts .toast").last()).toContainText("could not");
  expect(mediaRequests).toBeGreaterThan(0);
  expect(mediaRequests).toBeLessThanOrEqual(4);
  expect(streamRedirects).toBeLessThanOrEqual(2);
});

test("artist About section stops loading after profile lookup failures", async ({ page }) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic profile test uses the local mock backend.",
  );
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await loadMockPlaybackTrack(page, "artist-bio-unavailable", 55);
  await page.route("**/api/artists/profile?*", (route) =>
    route.fulfill({ status: 503, contentType: "application/json", body: "{}" }),
  );

  await page.getByRole("button", { name: "Artists" }).click();
  await page.locator(".artist-card-open").filter({ hasText: "Vervfy Test Artist" }).click();

  const about = page.locator(".artist-info");
  await expect(about).toHaveAttribute("aria-busy", "false", { timeout: 15_000 });
  await expect(about.locator(".artist-bio")).toHaveText(
    "No artist information is available yet.",
  );
  await expect(about.locator(".artist-bio")).not.toContainText("Looking up");
});

test("cancelled seeks preserve the playhead and the lyrics editor is labeled", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic playback test uses the local mock backend.",
  );
  await logInToMockLibrary(page);
  const trackCard = await loadMockPlaybackTrack(page, "cancelled-seek", 57);
  await trackCard.click();
  const audio = page.locator("audio");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0.5);

  const cancelSeek = async (seekBar: Locator) => {
    const bounds = await seekBar.boundingBox();
    expect(bounds).not.toBeNull();
    const seekY = (bounds?.y ?? 0) + (bounds?.height ?? 0) / 2;
    await page.mouse.move((bounds?.x ?? 0) + (bounds?.width ?? 0) * 0.1, seekY);
    await page.mouse.down();
    await expect
      .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused))
      .toBe(true);
    const pausedAt = await audio.evaluate((element) => (element as HTMLAudioElement).currentTime);
    const cancelX = (bounds?.x ?? 0) + (bounds?.width ?? 0) * 0.9;
    await page.mouse.move(cancelX, seekY);
    const timeAtCancellation = await seekBar.evaluate(
      (element, point) => {
        element.dispatchEvent(
          new PointerEvent("pointercancel", {
            bubbles: true,
            pointerId: 1,
            isPrimary: true,
            clientX: point.x,
            clientY: point.y,
          }),
        );
        const audio = document.querySelector("audio");
        return {
          currentTime: audio?.currentTime ?? 0,
          timestamp: performance.now(),
        };
      },
      { x: cancelX, y: seekY },
    );
    expect(timeAtCancellation.currentTime).toBeCloseTo(pausedAt, 1);
    await expect
      .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused))
      .toBe(false);
    await page.mouse.up();
    await audio.evaluate((element) => (element as HTMLAudioElement).pause());
    const afterCancel = await audio.evaluate((element, cancelledAt) => {
      const player = element as HTMLAudioElement;
      return {
        currentTime: player.currentTime,
        playbackRate: player.playbackRate,
        elapsed: (performance.now() - cancelledAt) / 1000,
      };
    }, timeAtCancellation.timestamp);
    expect(afterCancel.currentTime).toBeLessThanOrEqual(
      pausedAt + afterCancel.elapsed * afterCancel.playbackRate + 0.25,
    );
  };
  await cancelSeek(page.locator('.nowbar [aria-label="Track progress"]'));

  await page.locator('.nowbar button[aria-label="Lyrics"]').click();
  const lyricsDialog = page.getByRole("dialog", { name: "Lyrics" });
  await expect(lyricsDialog).toBeVisible();
  await lyricsDialog.getByRole("button", { name: "Play", exact: true }).click();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(
    false,
  );
  await cancelSeek(lyricsDialog.locator('[aria-label="Track progress"]'));
  await lyricsDialog.getByRole("button", { name: /Paste lyrics|Edit lyrics/ }).click();
  await expect(lyricsDialog.getByRole("textbox", { name: "Lyrics" })).toBeVisible();
});

test("mock-backend login, upload, playback, seeking, playlist, and Range flow", async ({
  page,
}) => {
  test.skip(
    externalApp || externalBackend,
    "This deterministic full-flow test uses the local mock backend.",
  );
  test.setTimeout(420_000);
  await page.route("https://audio-test.supabase.co/**", async route => {
      const response = await route.fetch({ url: route.request().url().replace("https://audio-test.supabase.co", mockBackend) });
    await route.fulfill({ response });
  });
  const wav = makeWav(1);
  const hydrationErrors: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && /hydrated|hydration mismatch/i.test(message.text())) {
      hydrationErrors.push(message.text());
    }
  });

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  const accountLoaded = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === "/api/me" &&
      response.ok(),
  );
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await accountLoaded;
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toBeVisible();
  await expect.poll(() => hydrationErrors).toEqual([]);
  await expect
    .poll(() => page.locator(".side-panel").evaluate((element) => getComputedStyle(element).position))
    .toBe("fixed");
  await expect
    .poll(() => page.locator(".shell").evaluate((element) => Math.round(element.getBoundingClientRect().height)))
    .toBeGreaterThanOrEqual(await page.evaluate(() => window.innerHeight - 2));
  await expect(page.locator(".home-profile-avatar img")).toBeVisible();
  await expect
    .poll(() => page.locator(".side-panel").evaluate((element) => element.hasAttribute("inert") && element.getAttribute("aria-hidden") === "true"))
    .toBe(true);

  await page.getByRole("button", { name: "Playlists" }).click();
  await expect(page.locator(".view-title")).toHaveText("Playlists");
  await page.getByRole("button", { name: "New playlist" }).first().click();
  await page.getByLabel("Playlist name").fill(`Playwright ${Date.now()}`);
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.locator(".view-title")).toContainText("Playwright");

  await page.getByRole("button", { name: "Library", exact: true }).click();
  const audioInputs = page.locator(".hidden-input[type='file']");
  await expect(audioInputs).toHaveCount(2);
  await expect(audioInputs.nth(0)).toHaveAttribute(
    "accept",
    "audio/*,.mp3,.m4a,.wav,.flac,.ogg,.oga,.aac,.opus,.weba",
  );
  await expect(audioInputs.nth(1)).toHaveAttribute(
    "accept",
    "audio/*,.mp3,.m4a,.wav,.flac,.ogg,.oga,.aac,.opus,.weba",
  );
  await page.locator(".hidden-input").first().setInputFiles(
    [
      ...Array.from({ length: 60 }, (_, index) => ({
        name: `pw-batch-${String(index + 1).padStart(2, "0")}.wav`,
        mimeType: "audio/wav",
        buffer: wav,
      })),
      { name: "not-a-song.mp4", mimeType: "video/mp4", buffer: Buffer.from("video") },
      { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("notes") },
    ],
  );

  await expect(page.locator(".toasts .toast").last()).toContainText("Saved 60 tracks", {
    timeout: 10_000,
  });
  await expect(page.locator(".card")).toHaveCount(60, { timeout: 150_000 });
  const trackCard = page.locator(".card").filter({ hasText: "pw-batch-01" });
  await expect(trackCard).toBeVisible();
  await trackCard.getByRole("button", { name: "More options for pw-batch-01" }).click();
  const trackMenu = page.getByRole("menu", { name: "Options for pw-batch-01" });
  await expect(trackMenu.getByRole("menuitem", { name: "Play next" })).toBeVisible();
  await expect(trackMenu.getByRole("menuitem", { name: "Add to playlist" })).toBeVisible();
  await expect(trackMenu.getByRole("menuitem", { name: "Download for offline" })).toBeVisible();
  await expect(trackMenu.getByRole("menuitem", { name: "View artist: Vervfy Test Artist" })).toBeVisible();
  await trackMenu.getByRole("menuitem", { name: "Download for offline" }).click();
  await expect(page.locator(".toasts .toast").last()).toContainText(
    "Downloaded “pw-batch-01” for offline listening.",
  );
  await page.reload();
  await expect(trackCard).toBeVisible();
  await trackCard.getByRole("button", { name: "More options for pw-batch-01" }).click();
  const savedTrackMenu = page.getByRole("menu", { name: "Options for pw-batch-01" });
  await savedTrackMenu.getByRole("menuitem", { name: "Remove offline download" }).click();
  await expect(page.locator(".toasts .toast").last()).toContainText(
    "Removed “pw-batch-01” from offline storage.",
  );
  await trackCard.getByRole("button", { name: "More options for pw-batch-01" }).click();
  await expect(page.getByRole("menuitem", { name: "Download for offline" })).toBeVisible();
  const savedArtistMenuItem = page
    .getByRole("menu", { name: "Options for pw-batch-01" })
    .getByRole("menuitem", { name: "View artist: Vervfy Test Artist" });
  await expect(savedArtistMenuItem).toBeVisible();
  await savedArtistMenuItem.click();
  await expect(page.getByRole("heading", { name: "Vervfy Test Artist" })).toBeVisible();
  await page.getByRole("button", { name: "Library", exact: true }).click();
  await expect(trackCard).toBeVisible();
  const playbackRange = page.waitForRequest((request) =>
    /\/api\/tracks\/playwright-track-\d+\/stream$/.test(request.url()) &&
    request.headers().range === "bytes=0-"
  );
  await page.locator(".card").filter({ hasText: "pw-batch-60" }).click();
  await playbackRange;
  const audio = page.locator("audio");
  await expect(page.locator(".now-title")).toHaveText("pw-batch-60");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0);
  await page.locator("audio").evaluate((element) => {
    element.dispatchEvent(new Event("ended"));
  });
  await expect(page.locator(".now-title")).toHaveText("pw-batch-01");
  await audio.evaluate((element) => {
    (element as HTMLAudioElement).playbackRate = 0.1;
  });
  await page.locator('.nowbar button[title="Queue"]').click();
  await expect(page.getByRole("complementary", { name: "Up next" })).toHaveClass(/open/);
  await expect
    .poll(() => page.locator(".side-panel").evaluate((element) => !element.hasAttribute("inert") && !element.hasAttribute("aria-hidden")))
    .toBe(true);
  await expect
    .poll(() => page.locator(".side-panel").evaluate((element) => {
      const rect = element.getBoundingClientRect();
      return Math.round(window.innerWidth - rect.right);
    }))
    .toBe(0);
  await page.getByRole("button", { name: "Close queue" }).click();

  await page.getByRole("button", { name: "Repeat: off" }).click();
  await expect(page.getByRole("button", { name: "Repeat: all" })).toBeVisible();
  await page.getByRole("button", { name: "Repeat: all" }).click();
  await expect(page.getByRole("button", { name: "Repeat: one" })).toBeVisible();
  await page.getByRole("button", { name: "Repeat: one" }).click();
  await expect(page.getByRole("button", { name: "Repeat: off" })).toBeVisible();

  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).duration))
    .toBeGreaterThan(5);
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0);
  const content = page.locator(".content");
  await content.evaluate((element) => element.scrollTo(0, 500));
  await expect
    .poll(() => content.evaluate((element) => element.scrollTop))
    .toBe(500);
  await page.waitForTimeout(750);
  const expectedScrollPosition = await content.evaluate(
    (element) => Math.min(500, element.scrollHeight - element.clientHeight),
  );
  await expect
    .poll(() => content.evaluate((element) => element.scrollTop))
    .toBe(expectedScrollPosition);
  await page.locator("#nowbar").getByRole("button", { name: "Pause", exact: true }).click();
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused))
    .toBe(true);
  await page.setViewportSize({ width: 360, height: 812 });
  await page.locator('.nowbar button[aria-label="Lyrics"]').click();
  await expect(page.getByRole("dialog", { name: "Lyrics" })).toBeVisible();
  const lyricsControls = page.locator(".lyrics-player");
  for (const label of ["Previous track", "Play", "Next track", "Shuffle", "Repeat: off"]) {
    await expect(lyricsControls.getByRole("button", { name: label, exact: true })).toBeVisible();
  }
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
  ).toBe(true);
  await audio.evaluate((element) => {
    const player = element as HTMLAudioElement;
    player.currentTime = 1;
    player.playbackRate = 0.25;
  });
  await lyricsControls.getByRole("button", { name: "Play", exact: true }).click();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(false);
  const lyricsSeek = page.locator('.lyrics-overlay [aria-label="Track progress"]');
  await expect(lyricsSeek).toBeVisible();
  const lyricsSeekBounds = await lyricsSeek.boundingBox();
  expect(lyricsSeekBounds).not.toBeNull();
  const lyricsSeekY = (lyricsSeekBounds?.y ?? 0) + (lyricsSeekBounds?.height ?? 0) / 2;
  await page.mouse.move((lyricsSeekBounds?.x ?? 0) + (lyricsSeekBounds?.width ?? 0) * 0.2, lyricsSeekY);
  await page.mouse.down();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(true);
  const lyricsPausedAt = await audio.evaluate((element) => (element as HTMLAudioElement).currentTime);
  await page.mouse.move((lyricsSeekBounds?.x ?? 0) + (lyricsSeekBounds?.width ?? 0) * 0.75, lyricsSeekY, { steps: 4 });
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeCloseTo(lyricsPausedAt, 1);
  await page.mouse.up();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(false);
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(3.5);
  await lyricsControls.getByRole("button", { name: "Pause", exact: true }).click();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(true);
  await audio.evaluate((element) => { (element as HTMLAudioElement).playbackRate = 1; });
  await lyricsSeek.focus();
  await page.keyboard.press("End");
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(5.5);
  await audio.evaluate((element) => { (element as HTMLAudioElement).currentTime = 1; });
  await page.getByRole("button", { name: "Close lyrics" }).click();
  await page.setViewportSize({ width: 1280, height: 900 });

  await page.locator('.nowbar button[aria-label="Play"]').click();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(
    false,
  );

  const seekBar = page.locator('.nowbar [aria-label="Track progress"]');
  const progressMotion = await page.locator(".nowbar .seek-fill, .nowbar .seek-thumb").evaluateAll(
    (elements) => elements.map((element) => {
      const style = getComputedStyle(element);
      return {
        property: style.transitionProperty.split(",")[0].trim(),
        duration: style.transitionDuration.split(",")[0].trim(),
      };
    }),
  );
  expect(progressMotion).toEqual([
    { property: "width", duration: "0.25s" },
    { property: "left", duration: "0.25s" },
  ]);
  const bounds = await seekBar.boundingBox();
  expect(bounds).not.toBeNull();
  const seekY = (bounds?.y ?? 0) + (bounds?.height ?? 0) / 2;
  await page.mouse.move((bounds?.x ?? 0) + (bounds?.width ?? 0) * 0.2, seekY);
  await page.mouse.down();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(true);
  const pausedAt = await audio.evaluate((element) => (element as HTMLAudioElement).currentTime);
  await page.mouse.move((bounds?.x ?? 0) + (bounds?.width ?? 0) * 0.75, seekY, { steps: 4 });
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeCloseTo(pausedAt, 1);
  await page.mouse.up();
  await expect.poll(() => audio.evaluate((element) => (element as HTMLAudioElement).paused)).toBe(false);
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(3.5);
  await audio.evaluate((element) => (element as HTMLAudioElement).pause());

  const streamUrl = await audio.evaluate((element) => (element as HTMLAudioElement).currentSrc);
  const rangeStatus = await page.evaluate(async (url) => {
    const response = await fetch(url, {
      headers: { Range: "bytes=0-1" },
      cache: "no-store",
    });
    return {
      status: response.status,
      contentRange: response.headers.get("Content-Range"),
    };
  }, streamUrl);
  expect(rangeStatus.status).toBe(206);
  expect(rangeStatus.contentRange).toMatch(/^bytes 0-1\//);
});

test("real-backend login, upload, playback, seek, playlist, and Range flow", async ({ page }) => {
  test.skip(
    !username || !password || !externalBackend,
    "Set PLAYWRIGHT_BACKEND_URL, PLAYWRIGHT_USERNAME, and PLAYWRIGHT_PASSWORD for a real backend.",
  );

  await page.goto("/login");
  await page.getByLabel("Username").fill(username!);
  await page.getByLabel("Password", { exact: true }).fill(password!);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page)
    .toHaveURL(/\/$/, { timeout: 15_000 })
    .catch(async () => {
      const message = await page.getByRole("alert").textContent().catch(() => null);
      throw new Error(
        message
          ? `FastAPI rejected the test login: ${message.trim()}`
          : `Login did not redirect to the app (current URL: ${page.url()}).`,
      );
    });
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toBeVisible();

  await page.getByRole("button", { name: "Playlists", exact: true }).click();
  await page.getByRole("button", { name: "New playlist" }).first().click();
  await page.getByLabel("Playlist name").fill(`Playwright ${Date.now()}`);
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.locator(".view-title")).toContainText("Playwright");

  await page.getByRole("button", { name: "Library", exact: true }).click();
  await page.locator(".hidden-input").first().setInputFiles({
    name: "playwright-smoke.wav",
    mimeType: "audio/wav",
    buffer: makeWav(),
  });

  const trackCard = page.locator(".card").filter({ hasText: "playwright-smoke" });
  await expect(trackCard).toBeVisible({ timeout: 75_000 });
  await trackCard.click();

  const audio = page.locator("audio");
  await expect
    .poll(
      () =>
        audio.evaluate((element) => (element as HTMLAudioElement).duration),
      { timeout: 30_000 },
    )
    .toBeGreaterThan(5);
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(0);
  await page.locator('.nowbar button[title="Play/Pause"]').click();

  const seekBar = page.locator('.nowbar [aria-label="Track progress"]');
  const bounds = await seekBar.boundingBox();
  expect(bounds).not.toBeNull();
  await seekBar.click({
    position: { x: (bounds?.width ?? 0) * 0.75, y: (bounds?.height ?? 0) / 2 },
  });
  await expect
    .poll(() => audio.evaluate((element) => (element as HTMLAudioElement).currentTime))
    .toBeGreaterThan(3.5);

  const streamUrl = await audio.evaluate((element) => (element as HTMLAudioElement).currentSrc);
  const rangeStatus = await page.evaluate(async (url) => {
    const response = await fetch(url, {
      headers: { Range: "bytes=0-1" },
      cache: "no-store",
    });
    return {
      status: response.status,
      contentRange: response.headers.get("Content-Range"),
    };
  }, streamUrl);
  expect(rangeStatus.status).toBe(206);
});
