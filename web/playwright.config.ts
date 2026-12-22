import { defineConfig, devices } from "@playwright/test";
import { execFileSync } from "node:child_process";

function reservePort() {
  return Number(execFileSync(process.execPath, ["-e", "const n=require('node:net');const s=n.createServer();s.listen(0,'127.0.0.1',()=>{console.log(s.address().port);s.close()})"], { encoding: "utf8" }).trim());
}
const localRun = !process.env.PLAYWRIGHT_BASE_URL;
const useExternalServer = Boolean(process.env.PLAYWRIGHT_BASE_URL);
const testInstanceId = process.env.PLAYWRIGHT_TEST_INSTANCE_ID ?? `pw-${process.pid}-${Date.now()}`;
const internalBaseURL = process.env.VERVFY_PW_INTERNAL_BASE_URL;
const internalBackendURL = process.env.VERVFY_PW_INTERNAL_BACKEND_URL;
const mockPort = localRun && !process.env.PLAYWRIGHT_BACKEND_URL
  ? internalBackendURL ? Number(new URL(internalBackendURL).port) : reservePort()
  : 8100;
const appPort = localRun
  ? internalBaseURL ? Number(new URL(internalBaseURL).port) : reservePort()
  : 3100;
const baseURL = process.env.PLAYWRIGHT_BASE_URL ?? internalBaseURL ?? `http://127.0.0.1:${appPort}`;
const backendURL = process.env.PLAYWRIGHT_BACKEND_URL ?? internalBackendURL ?? `http://127.0.0.1:${mockPort}`;
const actualMockPort = process.env.PLAYWRIGHT_BACKEND_URL ? 8100 : mockPort;
if (localRun) {
  // Playwright reloads this config inside workers. Reuse the main process's
  // reserved ports instead of attempting a second reservation in each worker.
  process.env.VERVFY_PW_INTERNAL_BASE_URL = baseURL;
  process.env.VERVFY_PW_INTERNAL_BACKEND_URL = backendURL;
  process.env.PLAYWRIGHT_MOCK_BACKEND_URL = backendURL;
}
const useProductionServer = process.env.PLAYWRIGHT_USE_PRODUCTION_SERVER === "1";
// Avoid silently reusing stale local processes; opt in only for a known server.
const reuseExistingServer = process.env.PLAYWRIGHT_REUSE_SERVER === "1";

export default defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: 1,
  reporter: "list",
  timeout: 90_000,
  expect: { timeout: 15_000 },
  use: {
    baseURL,
    launchOptions: { env: { PLAYWRIGHT_BASE_URL: baseURL, PLAYWRIGHT_MOCK_BACKEND_URL: backendURL } },
    trace: "retain-on-failure",
    ...devices["Desktop Chrome"],
  },
  projects: [{
    name: "chromium",
    use: { ...devices["Desktop Chrome"], baseURL },
  }],
  webServer: useExternalServer
    ? undefined
    : [
        ...(process.env.PLAYWRIGHT_BACKEND_URL
          ? []
          : [
              {
                command: "node tests/mock-backend.mjs",
                env: {
                  PLAYWRIGHT_MOCK_BACKEND_URL: backendURL,
                  PORT: String(actualMockPort),
                  TEST_INSTANCE_ID: testInstanceId,
                  TEST_FRONTEND_ORIGIN: baseURL,
                  VERVFY_MOCK_SECURE_MEDIA: useProductionServer ? "1" : "0",
                },
                url: `${backendURL}/__health/${testInstanceId}`,
                reuseExistingServer: false,
                timeout: 30_000,
              },
            ]),
        {
          command: useProductionServer
            ? `npm run build && npm run start -- --hostname 127.0.0.1 --port ${appPort}`
            : `npm run dev -- --webpack --hostname 127.0.0.1 --port ${appPort}`,
          url: baseURL,
          reuseExistingServer,
          timeout: 180_000,
          env: {
            ...process.env,
            PLAYWRIGHT_MOCK_BACKEND_URL: backendURL,
            BACKEND_URL: backendURL,
            SITE_URL: baseURL,
            VERVFY_ENVIRONMENT: "test",
          },
        },
      ],
});
