import { defineConfig } from "@playwright/test";
import base from "./playwright.config";

const baseURL = "http://127.0.0.1:3100";
const mockBackendURL = "http://127.0.0.1:8100";
// The shared config reserves dynamic ports for dev runs. This config always
// starts its own fixed production app and mock backend, so align test helpers.
process.env.PLAYWRIGHT_MOCK_BACKEND_URL = mockBackendURL;

// Build once with test-only BACKEND_URL and SITE_URL, then avoid dev compilation
// timing in playback/security assertions. Never points at a hosted environment.
export default defineConfig({
  ...base,
  testMatch: [
    "audio-security.spec.ts",
    "playback-transitions.spec.ts",
    "connect.spec.ts",
    "release-critical-auth-playback.spec.ts",
  ],
  use: {
    ...(base.use ?? {}),
    baseURL,
    launchOptions: {
      ...base.use?.launchOptions,
      env: {
        ...base.use?.launchOptions?.env,
        PLAYWRIGHT_MOCK_BACKEND_URL: mockBackendURL,
      },
    },
  },
  projects: (base.projects ?? []).map((project) => ({
    ...project,
    use: { ...project.use, baseURL },
  })),
  webServer: [
    { command: "node tests/mock-backend.mjs", url: "http://127.0.0.1:8100/__health", reuseExistingServer: false,
      env: { ...process.env, VERVFY_MOCK_SECURE_MEDIA: "1" } },
    {
      command: "node node_modules/next/dist/bin/next start --hostname 127.0.0.1 --port 3100",
      url: "http://127.0.0.1:3100", reuseExistingServer: false,
      env: { ...process.env, BACKEND_URL: "http://127.0.0.1:8100", SITE_URL: "http://127.0.0.1:3100", VERVFY_ENVIRONMENT: "test" },
    },
  ],
});
