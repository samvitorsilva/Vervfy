import { expect, test, type Page } from "@playwright/test";

const mockBackend = process.env.PLAYWRIGHT_MOCK_BACKEND_URL ?? "http://127.0.0.1:8100";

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

async function logIn(page: Page): Promise<void> {
  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  const accountResponse = page.waitForResponse((response) =>
    new URL(response.url()).pathname === "/api/me" && response.ok(),
  );
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await accountResponse;
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toBeVisible();
}

test("expired or absent session cannot access the account API", async ({ page }) => {
  await page.goto("/login");
  const unauthorized = await page.request.get("http://127.0.0.1:8100/api/me");
  expect(unauthorized.status()).toBe(401);
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await logIn(page);
});

test("authenticated upload plays, seeks, and returns valid HTTP byte ranges", async ({ page }) => {
  test.setTimeout(180_000);
  await logIn(page);
  await page.route("https://audio-test.supabase.co/**", async route => {
    const response = await route.fetch({
      url: route.request().url().replace("https://audio-test.supabase.co", mockBackend),
    });
    await route.fulfill({ response });
  });

  // Production upload responses include a private playback lease URL. The
  // mock's generic legacy upload response omits it, so add that field here.
  await page.route("**/api/library/upload", async route => {
    const response = await route.fetch();
    const track = await response.json() as { id: string };
    await route.fulfill({
      response,
      json: { ...track, lease_url: `/api/tracks/${track.id}/playback-lease` },
    });
  });

  const upload = page.waitForResponse((response) =>
    new URL(response.url()).pathname === "/api/library/upload" && response.ok(),
  );
  await page.locator(".hidden-input[type='file']").first().setInputFiles({
    name: "release-critical.wav",
    mimeType: "audio/wav",
    buffer: makeWav(),
  });
  const uploaded = await upload;
  const track = await uploaded.json() as { id: string; title: string };
  expect(track.id).toMatch(/^playwright-track-\d+$/);
  await expect(page.locator(".card").filter({ hasText: "release-critical" })).toBeVisible();

  const rangeRequest = page.waitForRequest((request) =>
    request.url().includes(`/storage/v1/object/sign/songs/${track.id}.wav`) &&
    request.headers().range === "bytes=0-",
  );
  await page.locator(".card").filter({ hasText: "release-critical" }).click();
  await rangeRequest;
  const audio = page.locator("audio");
  await expect(page.locator(".now-title")).toHaveText("release-critical");
  await expect.poll(() => audio.evaluate((element) =>
    (element as HTMLAudioElement).currentTime,
  )).toBeGreaterThan(0);

  const seekBar = page.locator('.nowbar [aria-label="Track progress"]');
  const bounds = await seekBar.boundingBox();
  expect(bounds).not.toBeNull();
  await seekBar.click({ position: { x: (bounds?.width ?? 1) * 0.65, y: (bounds?.height ?? 1) / 2 } });
  await expect.poll(() => audio.evaluate((element) =>
    (element as HTMLAudioElement).currentTime,
  )).toBeGreaterThan(3);

  const signedUrl = await audio.evaluate((element) => (element as HTMLAudioElement).currentSrc);
  const response = await page.evaluate(async (url) => {
    const result = await fetch(url, { headers: { Range: "bytes=0-1" }, cache: "no-store" });
    return { status: result.status, contentRange: result.headers.get("Content-Range") };
  }, signedUrl);
  expect(response.status).toBe(206);
  expect(response.contentRange).toMatch(/^bytes 0-1\/\d+$/);
});
