import { expect, test } from "@playwright/test";

test("crossfade switch and duration are clear and usable across screen sizes", async ({ page, baseURL }, testInfo) => {
  const origin = new URL(baseURL!).origin;
  await page.route(/^https:\/\//, (route) => route.abort());
  await page.context().addCookies([
    { name: "vervfy_playwright_session", value: "authenticated", url: origin },
    { name: "auralis_session", value: "authenticated", url: origin },
  ]);
  await page.addInitScript(() => {
    localStorage.setItem("vervfy:crossfade", JSON.stringify({ enabled: false, seconds: 3 }));
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await page.getByRole("button", { name: "Open account", exact: true }).click();

  const account = page.locator(".account-view:not(.app-skeleton-account)");
  await expect(account).toBeVisible();
  const setting = account.locator(".crossfade-setting");
  const toggle = setting.getByRole("switch", { name: "Enable crossfade" });
  const duration = setting.getByRole("slider", { name: "Crossfade length" });

  await expect(toggle).toHaveAttribute("aria-checked", "false");
  await expect(duration).toBeDisabled();
  await toggle.focus();
  await page.keyboard.press("Space");
  await expect(toggle).toHaveAttribute("aria-checked", "true");
  await expect(duration).toBeEnabled();
  await duration.focus();
  await page.keyboard.press("ArrowRight");
  await expect(setting.locator("output")).toHaveText("4s");

  await setting.screenshot({ path: testInfo.outputPath("crossfade-desktop.png") });
  await page.setViewportSize({ width: 390, height: 844 });
  await setting.screenshot({ path: testInfo.outputPath("crossfade-mobile.png") });

  await toggle.focus();
  await page.keyboard.press("Space");
  await expect(toggle).toHaveAttribute("aria-checked", "false");
  await expect(duration).toBeDisabled();
  await expect(setting).toHaveJSProperty("scrollWidth", await setting.evaluate((el) => el.clientWidth));
});
