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

  await page.route("**/api/tracks", (route) => route.fulfill({ json: { tracks: [{
    id: "playwright-track-77", title: "Connect test track", artist: "Test Artist", album: "Test Album",
    duration: 30, has_cover: false, cover_source: "placeholder", cover_url: "/api/tracks/playwright-track-77/cover",
    stream_url: "/api/tracks/playwright-track-77/stream", custom_lyrics: null,
  }] } }));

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
  let remoteState: Record<string, unknown> = {
    device_id: "remote-phone", track_id: "playwright-track-77", position_seconds: 12,
    playing: true, revision: 4, repeat: "all", shuffle: false,
  };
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
        if (value.type === "command" && typeof value.command === "object" && value.command) {
          const command = value.command as Record<string, unknown>;
          if (command.action === "pause") remoteState = { ...remoteState, playing: false };
          if (command.action === "play") remoteState = { ...remoteState, playing: true };
          if (command.action === "previous" || command.action === "next") remoteState = { ...remoteState, position_seconds: 0 };
          if (command.action === "seek") remoteState = { ...remoteState, position_seconds: command.position_seconds };
          if (command.action === "repeat") remoteState = { ...remoteState, repeat: command.repeat };
          if (command.action === "shuffle") remoteState = { ...remoteState, shuffle: command.shuffle };
          remoteState = { ...remoteState, revision: Number(remoteState.revision) + 1 };
          socket.send(JSON.stringify({ type: "snapshot", owner_device_id: "remote-phone", state: remoteState }));
        }
      } catch { /* malformed test traffic is ignored */ }
    });
    socket.send(JSON.stringify({
      type: "hello",
      device_id: localDeviceId,
      owner_device_id: "remote-phone",
      state: remoteState,
      devices: [
        { device_id: localDeviceId, device_type: "computer", connected: true, active: false },
        { device_id: "remote-phone", device_type: "phone", connected: true, active: true },
      ],
    }));
  });

  await page.route("**/api/tracks", (route) => route.fulfill({ json: { tracks: [{
    id: "playwright-track-77", title: "Connect test track", artist: "Test Artist", album: "Test Album",
    duration: 30, has_cover: false, cover_source: "placeholder",
    cover_url: "/api/tracks/playwright-track-77/cover",
    stream_url: "/api/tracks/playwright-track-77/stream",
  }] } }));

  await page.goto("/login");
  await page.getByLabel("Nome de usuário").fill("playwright");
  await page.getByLabel("Senha", { exact: true }).fill("playwright-test-password");
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.reload();
  const card = page.locator(".card").filter({ hasText: "Connect test track" });
  await expect(card).toBeVisible();
  const nowbar = page.locator("#nowbar");
  await expect(nowbar).not.toHaveClass(/hidden/);
  await expect(nowbar).toHaveClass(/remote-playing/);
  await expect(nowbar.getByText("Connect test track")).toBeVisible();
  await expect(nowbar.getByText("Reproduzindo no seu celular")).toBeVisible();
  await expect(nowbar.getByRole("button", { name: "Pausar" })).toBeVisible();
  const nowbarRepeat = nowbar.getByRole("button", { name: "Repetir: tudo" });
  await expect(nowbarRepeat).toHaveAttribute("aria-pressed", "true");
  const waitForCommand = async (action: string, predicate: (command: Record<string, unknown>) => boolean = () => true) => {
    await expect.poll(() => messages.some((message) => {
      if (message.type !== "command" || typeof message.command !== "object" || !message.command) return false;
      const command = message.command as Record<string, unknown>;
      return command.action === action && predicate(command);
    })).toBe(true);
  };

  for (const viewport of [{ width: 390, height: 844 }, { width: 768, height: 1024 }, { width: 1440, height: 900 }]) {
    await page.setViewportSize(viewport);
    const geometry = await nowbar.evaluate((bar) => {
      const rect = (element: Element) => {
        const { x, y, width, height } = element.getBoundingClientRect();
        return { x, y, width, height, right: x + width, bottom: y + height };
      };
      const regions = [".now-track", ".transport", ".now-extra"].map((selector) => {
        const element = bar.querySelector(selector);
        return element ? rect(element) : null;
      });
      const transport = bar.querySelector(".transport");
      const buttons = Array.from(bar.querySelectorAll(".transport-btns .tbtn"))
        .filter((button) => getComputedStyle(button).display !== "none")
        .map(rect);
      const seekRow = bar.querySelector(".seek-row");
      const seekParts = seekRow ? Array.from(seekRow.children).map(rect) : [];
      return { regions, buttons, seekParts, transport: transport ? rect(transport) : null };
    });
    const regions = geometry.regions.filter((region): region is NonNullable<typeof region> => Boolean(region));
    expect(regions).toHaveLength(3);
    for (let index = 0; index < regions.length - 1; index += 1) {
      expect(regions[index].right).toBeLessThanOrEqual(regions[index + 1].x + 1);
    }
    expect(geometry.buttons).toHaveLength(5);
    for (const button of geometry.buttons) {
      expect(button.x).toBeGreaterThanOrEqual(geometry.transport!.x - 1);
      expect(button.right).toBeLessThanOrEqual(geometry.transport!.right + 1);
    }
    expect(geometry.seekParts).toHaveLength(3);
    expect(geometry.seekParts[0].right).toBeLessThan(geometry.seekParts[1].x + 1);
    expect(geometry.seekParts[1].right).toBeLessThan(geometry.seekParts[2].x + 1);
  }

  await page.setViewportSize({ width: 390, height: 844 });
  await nowbar.locator(".tbtn-play").click();
  await waitForCommand("pause");
  await nowbar.locator(".tbtn-play").click();
  await waitForCommand("play");
  await nowbar.locator(".transport-btns .tbtn").nth(1).click();
  await waitForCommand("previous");
  await nowbar.locator(".transport-btns .tbtn").nth(3).click();
  await waitForCommand("next");
  await nowbar.getByRole("slider", { name: "Progresso da faixa" }).focus();
  await page.keyboard.press("ArrowRight");
  await waitForCommand("seek");
  await nowbarRepeat.click();
  await waitForCommand("repeat", (command) => command.repeat === "one");
  await nowbar.locator(".transport-btns .tbtn").first().click();
  await waitForCommand("shuffle", (command) => command.shuffle === true);
});
