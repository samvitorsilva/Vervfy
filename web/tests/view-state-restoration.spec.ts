import { expect, test, type Locator, type Page } from "@playwright/test";

function makeTracks(count: number, withCovers = false) {
  return Array.from({ length: count }, (_, index) => {
    const number = index + 1;
    return {
      id: `track-${number}`,
      title: `Song ${number}`,
      artist: `Artist ${String(number).padStart(3, "0")}`,
      album: `Album ${number}`,
      duration: 180,
      has_cover: withCovers,
      cover_source: withCovers ? "upload" : "placeholder",
      cover_url: `/api/tracks/track-${number}/cover`,
      stream_url: `/api/tracks/track-${number}/stream`,
    };
  });
}

async function clickVisibleInContent(page: Page, target: Locator, content: Locator) {
  let targetBox = await target.boundingBox();
  let contentBox = await content.boundingBox();
  if (!targetBox || !contentBox) throw new Error("Expected the target and content scroller to be visible.");
  await page.mouse.move(targetBox.x + targetBox.width / 2, targetBox.y + targetBox.height / 2);
  targetBox = await target.boundingBox();
  contentBox = await content.boundingBox();
  if (!targetBox || !contentBox) throw new Error("Expected the target and content scroller to remain visible.");
  expect(targetBox.x).toBeGreaterThanOrEqual(contentBox.x);
  expect(targetBox.y).toBeGreaterThanOrEqual(contentBox.y);
  expect(targetBox.x + targetBox.width).toBeLessThanOrEqual(contentBox.x + contentBox.width);
  expect(targetBox.y + targetBox.height).toBeLessThanOrEqual(contentBox.y + contentBox.height);
  const hitTarget = await target.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
    return hit === element || (hit !== null && element.contains(hit));
  });
  expect(hitTarget).toBe(true);
  const scrollTopBeforeClick = await content.evaluate((element) => element.scrollTop);
  await page.mouse.click(targetBox.x + targetBox.width / 2, targetBox.y + targetBox.height / 2);
  return scrollTopBeforeClick;
}

async function setupLargeLibrary(page: Page, trackCount = 80, withCovers = false) {
  const tracks = makeTracks(trackCount, withCovers);
  const playlists = Array.from({ length: 40 }, (_, index) => ({
    id: `pl-${index + 1}`,
    name: `Playlist ${index + 1}`,
    trackIds: [tracks[index % tracks.length].id],
  }));
  let activeCoverRequests = 0;
  let peakCoverRequests = 0;
  let completedCoverRequests = 0;

  await page.route(/^https:\/\//, (route) => route.abort());
  await page.context().addCookies([
    {
      name: "auralis_session",
      value: "test-hint-only",
      url: process.env.PLAYWRIGHT_BASE_URL ?? "http://127.0.0.1:3100",
    },
  ]);
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/me") return route.fulfill({ json: { id: "account-one", username: "Tester", has_password: true } });
    if (path === "/api/csrf") return route.fulfill({ json: { csrf_token: "test-csrf" } });
    if (path === "/api/tracks") return route.fulfill({ json: { tracks } });
    if (withCovers && /^\/api\/tracks\/track-\d+\/cover$/.test(path)) {
      activeCoverRequests += 1;
      peakCoverRequests = Math.max(peakCoverRequests, activeCoverRequests);
      await new Promise((resolve) => setTimeout(resolve, 100));
      try {
        await route.fulfill({
          contentType: "image/svg+xml",
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300"><rect width="300" height="300" fill="#6248a8"/></svg>',
        });
      } finally {
        activeCoverRequests -= 1;
        completedCoverRequests += 1;
      }
      return;
    }
    if (path === "/api/library/state") return route.fulfill({ headers: { ETag: '"v1"' }, json: { favorites: [], playlists } });
    if (path === "/api/library/listening") {
      return route.fulfill({
        json: {
          lastPlayedAt: {},
          month: { playCount: 0, listenedSeconds: 0, topTracks: [], topArtists: [] },
          year: { playCount: 0, listenedSeconds: 0, topTracks: [], topArtists: [] },
          monthStart: 0,
          asOf: 0,
          yearLabel: "2026",
        },
      });
    }
    if (path === "/api/tracks/covers") return route.fulfill({ json: { covers: {}, pending: false } });
    if (path === "/api/artists/images") return route.fulfill({ json: { artists: {} } });
    if (path === "/api/artists/profile") return route.fulfill({ json: { profile: null } });
    if (path === "/api/config") return route.fulfill({ json: {} });
    return route.fulfill({ status: 404, json: { detail: "Not found" } });
  });

  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator(".card")).toHaveCount(trackCount);
  return {
    get activeCoverRequests() { return activeCoverRequests; },
    get peakCoverRequests() { return peakCoverRequests; },
    get completedCoverRequests() { return completedCoverRequests; },
  };
}

test("artists view restores scroll on browser back, forward, and rail exit", async ({ page }) => {
  await setupLargeLibrary(page);
  const content = page.locator(".content");

  await page.getByRole("button", { name: "Artists", exact: true }).click();
  await expect(page.locator(".artist-card")).toHaveCount(80);

  const targetCard = page.locator(".artist-card-open", { hasText: "Artist 022" });
  await targetCard.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const scrollBeforeOpen = await clickVisibleInContent(page, targetCard, content);
  expect(scrollBeforeOpen).toBeGreaterThan(300);

  await expect(page.locator(".artist-name")).toHaveText("Artist 022");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(0);

  await content.evaluate((el) => { el.scrollTop = 180; });
  const artistScroll = await content.evaluate((el) => el.scrollTop);

  await page.goBack();
  await expect(page.locator(".artist-card")).toHaveCount(80);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(scrollBeforeOpen);

  await page.goForward();
  await expect(page.locator(".artist-name")).toHaveText("Artist 022");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(artistScroll);

  await page.getByRole("button", { name: "Artists", exact: true }).click();
  await expect(page.locator(".artist-card")).toHaveCount(80);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(scrollBeforeOpen);
});

test("mobile restores the nested content scroller on browser navigation", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await setupLargeLibrary(page);
  const content = page.locator(".content");

  await page.getByRole("button", { name: "Artists", exact: true }).click();
  await expect(page.locator(".artist-card")).toHaveCount(80);

  const targetCard = page.locator(".artist-card-open", { hasText: "Artist 022" });
  await targetCard.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const scrollBeforeOpen = await clickVisibleInContent(page, targetCard, content);
  expect(scrollBeforeOpen).toBeGreaterThan(300);
  expect(await page.evaluate(() => window.scrollY)).toBe(0);

  await expect(page.locator(".artist-name")).toHaveText("Artist 022");
  await page.goBack();
  await expect(page.locator(".artist-card")).toHaveCount(80);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(scrollBeforeOpen);

  await page.goForward();
  await expect(page.locator(".artist-name")).toHaveText("Artist 022");
  await content.evaluate((el) => { el.scrollTop = 180; });
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(180);
  await page.goBack();
  await expect(page.locator(".artist-card")).toHaveCount(80);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(scrollBeforeOpen);
});

test("search filter and scroll state are preserved per view across navigation", async ({ page }) => {
  await setupLargeLibrary(page, 120);
  const content = page.locator(".content");
  const searchInput = page.locator(".search-wrap input");

  await page.getByRole("button", { name: "Artists", exact: true }).click();
  await searchInput.fill("Artist 0");
  await expect(page.locator(".artist-card")).toHaveCount(99);

  const targetCard = page.locator(".artist-card-open", { hasText: "Artist 020" });
  await targetCard.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const expectedScroll = await clickVisibleInContent(page, targetCard, content);
  expect(expectedScroll).toBeGreaterThan(200);

  await expect(page.locator(".artist-name")).toHaveText("Artist 020");
  await expect(searchInput).toHaveValue("");
  await expect(page.locator(".artist-page .card")).toHaveCount(1);

  await page.goBack();
  await expect(searchInput).toHaveValue("Artist 0");
  await expect(page.locator(".artist-card")).toHaveCount(99);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(expectedScroll);

  // Also test exiting via the Artists rail button restores both search and scroll.
  await clickVisibleInContent(
    page,
    page.locator(".artist-card-open", { hasText: "Artist 020" }),
    content,
  );
  await expect(page.locator(".artist-name")).toHaveText("Artist 020");
  await page.getByRole("button", { name: "Artists", exact: true }).click();
  await expect(searchInput).toHaveValue("Artist 0");
  await expect(page.locator(".artist-card")).toHaveCount(99);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(expectedScroll);
});

test("playlists and library views restore scroll state on exit and after reload", async ({ page }) => {
  await setupLargeLibrary(page);
  const content = page.locator(".content");

  const libraryArtistLink = page.locator(".card .artist-link").nth(24);
  await libraryArtistLink.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const libraryScroll = await clickVisibleInContent(page, libraryArtistLink, content);
  expect(libraryScroll).toBeGreaterThan(300);

  await expect(page.locator(".view-title")).toHaveText("Artist 025");
  await expect(page.locator(".artist-name")).toHaveText("Artist 025");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(0);

  await page.goBack();
  await expect(page.locator(".view-title")).toHaveText("Library");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(libraryScroll);

  await page.getByRole("button", { name: "Playlists", exact: true }).click();
  await expect(page.locator(".pl-card")).toHaveCount(40);
  const playlistCard = page.getByRole("button", { name: "Open playlist Playlist 25", exact: true });
  await playlistCard.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const playlistsScroll = await clickVisibleInContent(page, playlistCard, content);
  expect(playlistsScroll).toBeGreaterThan(200);

  await expect(page.locator(".view-title")).toHaveText("Playlist 25");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(0);

  const nestedArtistLink = page.locator(".content .artist-link").first();
  await expect(nestedArtistLink).toBeVisible();
  const playlistDetailScroll = await clickVisibleInContent(page, nestedArtistLink, content);
  await expect(page.locator(".artist-name")).toHaveText("Artist 025");
  await page.goBack();
  await expect(page.locator(".view-title")).toHaveText("Playlist 25");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(playlistDetailScroll);
  await page.goBack();
  await expect(page.locator(".pl-card")).toHaveCount(40);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(playlistsScroll);
  await page.goForward();
  await expect(page.locator(".view-title")).toHaveText("Playlist 25");
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(0);

  await page.getByRole("button", { name: "All playlists" }).click();
  await expect(page.locator(".pl-card")).toHaveCount(40);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(playlistsScroll);

  await clickVisibleInContent(
    page,
    page.getByRole("button", { name: "Open playlist Playlist 25", exact: true }),
    content,
  );
  await expect(page.locator(".view-title")).toHaveText("Playlist 25");
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(page.locator(".view-title")).toHaveText("Playlist 25");

  await page.goBack();
  await expect(page.locator(".pl-card")).toHaveCount(40);
  await expect.poll(() => content.evaluate((el) => el.scrollTop)).toBe(playlistsScroll);
});

test("cover bursts stay bounded and stable while scrolling and opening song options", async ({ page }) => {
  const viewports = [
    { width: 390, height: 844 },
    { width: 1280, height: 800 },
  ];
  await page.setViewportSize(viewports[0]);
  const artwork = await setupLargeLibrary(page, 120, true);
  const content = page.locator(".content");
  const targetCard = page.locator(".card").nth(40);

  await expect(page.locator(".card img").first()).toHaveAttribute("loading", "lazy");
  await expect(page.locator(".card img").first()).toHaveAttribute("width", "300");

  for (const [index, viewport] of viewports.entries()) {
    if (index > 0) await page.setViewportSize(viewport);
    await targetCard.scrollIntoViewIfNeeded();
    if (index === 0) {
      await expect.poll(() => artwork.activeCoverRequests).toBeGreaterThan(0);
      await targetCard.getByRole("button", { name: /More options for/ }).click();
      await expect(page.getByRole("menu")).toBeVisible();
    }
    const initialScroll = await content.evaluate((el) => el.scrollTop);
    const initialTop = await targetCard.evaluate((el) => el.getBoundingClientRect().top);
    await expect.poll(() => artwork.completedCoverRequests).toBeGreaterThan(0);
    await page.waitForTimeout(500);

    expect(artwork.peakCoverRequests).toBeLessThanOrEqual(6);
    expect(await content.evaluate((el) => el.scrollTop)).toBe(initialScroll);
    expect(await targetCard.evaluate((el) => el.getBoundingClientRect().top)).toBe(initialTop);
    expect(await page.locator(".card img.media-image-ready").count()).toBeGreaterThan(0);
  }
});
