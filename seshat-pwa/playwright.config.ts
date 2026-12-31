import { defineConfig, devices } from '@playwright/test';

/**
 * Playwright e2e configuration for seshat-pwa (FRE-400 WS3).
 *
 * All tests mock the backend (WebSocket + REST) entirely via
 * page.routeWebSocket() and page.route() — no live Seshat server required.
 * The webServer block builds and serves a production Next.js bundle so tests
 * run against the real compiled app, not a dev proxy.
 *
 * Run locally (headless):     npm run test:e2e
 * Run with browser UI:        npm run test:e2e -- --headed
 * Run in CI:                  npx playwright install --with-deps chromium && npm run test:e2e
 */
// E2E_PORT lets a second run use its own port while another worker's server holds 3100. With it
// set, a server that already listens is never reused: it could serve another build.
const PORT = process.env.E2E_PORT ?? '3100';

export default defineConfig({
  testDir: './e2e',
  timeout: 30_000,
  expect: { timeout: 5_000 },
  fullyParallel: false,   // single worker — tests share the Next.js server
  workers: 1,
  retries: 1,             // one retry catches rare race conditions in CI
  reporter: process.env.CI ? 'github' : 'list',

  use: {
    baseURL: `http://localhost:${PORT}`,
    headless: true,
    // No GATEWAY_TOKEN → no ticket fetch → WS URL has no query param,
    // which makes routeWebSocket matching simpler.
    ignoreHTTPSErrors: false,
  },

  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
    // FRE-2024: WebKit, for the outline jump and the growth of the composer (FRE-2034) only. The owner uses an iPhone. CI installs Chromium
    // only, so this project exists only when E2E_WEBKIT is set (`npx playwright install webkit`).
    ...(process.env.E2E_WEBKIT
      ? [
          {
            name: 'webkit',
            use: { ...devices['iPhone 13'] },
            testMatch: /(outline-jump|composer-flicker)\.spec\.ts/,
          },
        ]
      : []),
  ],

  webServer: {
    // Standalone output needs static + public co-located alongside server.js.
    command: [
      'npm run build',
      'cp -r public .next/standalone/public',
      'cp -r .next/static .next/standalone/.next/static',
      `PORT=${PORT} node .next/standalone/server.js`,
    ].join(' && '),
    url: `http://localhost:${PORT}`,
    reuseExistingServer: !process.env.CI && !process.env.E2E_PORT,
    timeout: 120_000,
    env: {
      NEXT_PUBLIC_SESHAT_URL: 'http://localhost:9000',
      NEXT_PUBLIC_GATEWAY_TOKEN: '',  // empty → no ticket fetch, no auth headers
    },
  },
});
