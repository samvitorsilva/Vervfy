import { expect, test } from "@playwright/test";

const externalBackend = Boolean(process.env.PLAYWRIGHT_BACKEND_URL);
const externalApp = Boolean(process.env.PLAYWRIGHT_BASE_URL);

test("Connect retries a playback claim after reconnecting", async ({ page }) => {
  test.skip(externalApp || externalBackend, "Connect UI tests use the local mock services.");
  let localDeviceId = "";
  let claimAttempts = 0;
  let releaseSecondClaim!: () => void;
  let resolveSecondClaim!: () => void;
  const secondClaim = new Promise<void>((resolve) => { resolveSecondClaim = resolve; });
  const secondClaimGate = new Promise<void>((resolve) => { releaseSecondClaim = resolve; });

  await page.addInitScript(() => localStorage.setItem("vervfy:language", "en"));
  await page.route("**/api/connect/config", (route) => route.fulfill({
    json: { enabled: true, websocket_url: "ws://127.0.0.1:8100/api/connect/ws" },
  }));
  await page.route("**/api/connect/ticket", async (route) => {
    localDeviceId = (route.request().postDataJSON() as { device_id: string }).device_id;
    await route.fulfill({ json: { ticket: "single-use-test-ticket", expires_in: 30 } });
  });
  await page.routeWebSocket("ws://127.0.0.1:8100/api/connect/ws", (socket) => {
    socket.onMessage(async (raw) => {
      if (typeof raw !== "string") return;
      const message = JSON.parse(raw) as Record<string, unknown>;
      if (message.type !== "claim") return;
      claimAttempts += 1;
      if (claimAttempts === 1) {
        socket.close({ code: 1008, reason: "policy violation" });
      } else if (claimAttempts === 2) {
        resolveSecondClaim();
        await secondClaimGate;
        socket.send(JSON.stringify({ type: "claim_ack", revision: message.revision }));
      }
    });
    socket.send(JSON.stringify({
      type: "hello",
      device_id: localDeviceId,
      owner_device_id: null,
      state: null,
      devices: [],
    }));
  });

  await page.goto("/login");
  await page.getByLabel("Username").fill("playwright");
  await page.getByLabel("Password", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.route("**/api/tracks", (route) => route.fulfill({ json: { tracks: [{
    id: "playwright-track-1", title: "Connect retry fixture", artist: "Test Artist", album: "Test Album",
    duration: 30, has_cover: false, cover_source: "placeholder",
    cover_url: "/api/tracks/playwright-track-1/cover",
    stream_url: "/api/tracks/playwright-track-1/stream",
    lease_url: "/api/tracks/playwright-track-1/playback-lease",
  }] } }));
  await page.context().route("https://audio-test.supabase.co/**", async (route) => {
    const response = await route.fetch({
      url: route.request().url().replace("https://audio-test.supabase.co", "http://127.0.0.1:8100"),
    });
    await route.fulfill({ response });
  });
  await page.reload();
  await page.getByRole("button", { name: "Play Connect retry fixture", exact: true }).click();
  await expect.poll(() => claimAttempts).toBe(1);
  await secondClaim;

  await releaseSecondClaim();
});

test("remote playback appears automatically without a device icon", async ({ page }) => {
  test.skip(externalApp || externalBackend, "Connect UI tests use the local mock services.");
  let localDeviceId = "";
  const messages: Record<string, unknown>[] = [];
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => localStorage.setItem("vervfy:language", "pt-BR"));
  await page.route("**/api/connect/config", (route) => route.fulfill({
    json: { enabled: true, websocket_url: "ws://127.0.0.1:8100/api/connect/ws" },
  }));
  await page.route("**/api/connect/ticket", async (route) => {
    const body = route.request().postDataJSON() as { device_id: string };
    localDeviceId = body.device_id;
    await route.fulfill({ json: { ticket: "single-use-test-ticket", expires_in: 30 } });
  });
  await page.routeWebSocket("ws://127.0.0.1:8100/api/connect/ws", (socket) => {
    socket.onMessage((raw) => {
      if (typeof raw !== "string") return;
      try {
        const value = JSON.parse(raw) as Record<string, unknown>;
        messages.push(value);
        if (value.type === "claim") socket.send(JSON.stringify({ type: "claim_ack", revision: value.revision }));
        if (value.type === "state") socket.send(JSON.stringify({ type: "state_ack", revision: value.revision }));
      } catch { /* malformed test traffic is ignored */ }
    });
    socket.send(JSON.stringify({
      type: "hello",
      device_id: localDeviceId,
      owner_device_id: "remote-phone",
      state: { device_id: "remote-phone", track_id: "playwright-track-77", position_seconds: 12, playing: true, revision: 4, repeat: "all" },
      devices: [
        { device_id: localDeviceId, device_type: "computer", connected: true, active: false },
        { device_id: "remote-phone", device_type: "phone", connected: true, active: true },
      ],
    }));
  });

  await page.goto("/login");
  await page.getByLabel("Nome de usuário").fill("playwright");
  await page.getByLabel("Senha", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.route("**/api/tracks", (route) => route.fulfill({ json: { tracks: [{
    id: "playwright-track-77", title: "Connect test track", artist: "Test Artist", album: "Test Album",
    duration: 30, has_cover: false, cover_source: "placeholder", cover_url: "/api/tracks/playwright-track-77/cover",
    stream_url: "/api/tracks/playwright-track-77/stream", custom_lyrics: null,
  }] } }));
  await page.reload();
  const card = page.locator(".card").filter({ hasText: "Connect test track" });
  await expect(card).toBeVisible();
  const nowbar = page.locator("#nowbar");
  await expect(nowbar).not.toHaveClass(/hidden/);
  await expect(nowbar).toHaveClass(/remote-playing/);
  await expect(nowbar.getByText("Connect test track")).toBeVisible();
  await expect(nowbar.getByText("Reproduzindo no seu celular")).toBeVisible();
  await expect(nowbar.getByRole("button", { name: "Pausar" })).toBeVisible();
  await expect(nowbar.locator('.player-control-mute, .player-control-queue, .player-control-visualizer')).toHaveCount(0);
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(nowbar.getByRole('button', { name: 'Pausar', exact: true })).toBeVisible();
    const fits = await nowbar.evaluate((bar) => {
      const bounds = bar.getBoundingClientRect();
      return [...bar.querySelectorAll('button')].filter(button => button.getClientRects().length).every(button => {
        const rect = button.getBoundingClientRect();
        return rect.left >= bounds.left && rect.right <= bounds.right && rect.top >= bounds.top && rect.bottom <= bounds.bottom;
      });
    });
    expect(fits).toBe(true);
    await page.screenshot({ path: `test-results/connect-remote-${width}.png` });
  }
  await page.locator('body').click({ position: { x: 600, y: 350 } });
  await page.keyboard.press('Space');
  await page.keyboard.press('Shift+ArrowRight');
  await page.keyboard.press('ArrowLeft');
  for (const action of ['pause', 'next', 'seek']) {
    await expect.poll(() => messages.some(message => {
      const command = message.command as Record<string, unknown> | undefined;
      return command?.action === action && command.target_device_id === 'remote-phone';
    })).toBe(true);
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await nowbar.getByRole('button', { name: 'Open player for Connect test track' }).click();
  await expect(page.locator('.mobile-player')).toBeVisible();
  await expect(page.locator('.mobile-player')).toHaveAttribute('data-playback-status', 'playing');
  await expect(page.locator('.mobile-secondary-actions').getByText('Fila', { exact: true })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 1440, height: 900 });
  const nowbarRepeat = nowbar.getByRole("button", { name: "Repetir: tudo" });
  await expect(nowbarRepeat).toHaveAttribute("aria-pressed", "true");
  await nowbarRepeat.click();
  await expect.poll(() => messages.some((message) => {
    if (message.type !== "command" || typeof message.command !== "object" || !message.command) return false;
    const command = message.command as Record<string, unknown>;
    return command.action === "repeat" && command.repeat === "one";
  })).toBe(true);
});
