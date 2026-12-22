// Open the real Seshat PWA as the probe user in a headless Chromium, send one turn and read what
// the page shows (FRE-1919). The Python parent `scripts/probe/browser_turn.py` starts this file. It
// reads one JSON document from stdin (the secrets never go in argv or in the environment) and
// writes one JSON document to stdout. Nothing else goes to stdout.
//
// How the Cloudflare Access headers reach the page, and where they do not:
//
// * Every HTTP request of the page passes `context.route`. The handler adds the two headers when
//   `policy.mjs` says the request goes to an allowed origin (exact scheme, host and port), and
//   sends every other request on as it is. The handler answers an allowed request itself
//   (`route.fetch` with `maxRedirects: 0`, then `route.fulfill`), so a redirect reaches the browser
//   as an answer. The browser follows it without the headers: `route.continue` with headers would
//   keep them on a redirect to another host (observed in Chromium).
// * A second check watches the wire: every answer, redirect hops included, names its request, and
//   a request to another origin that carries an Access header fails the run (`header_leaks`).
// * Service workers are blocked (`serviceWorkers: 'block'`). A service worker would fetch with
//   its own network path. The probe does not need one.
// * A WebSocket upgrade does not pass `context.route`, and Playwright cannot add a header to it.
//   The upgrade carries the Cloudflare Access cookie that the first HTTP answer sets. The browser
//   scopes that cookie to the host. A same-origin redirect also carries only the cookie.
// * The run records no trace, no HAR and no video. Those formats hold request headers.
//
// The browser closes in a `finally`, and a watchdog closes it when the run hangs.

import { createRequire } from 'node:module';
import { mkdirSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { buildPolicy, buildRedactor, leaksAccessHeaders, stripAccessHeaders, urlForLog } from './policy.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '..', '..', '..');
// The browser library is the one of seshat-pwa: its package-lock pins the version, and the
// browsers in ~/.cache/ms-playwright must match it.
const requirePwa = createRequire(path.join(repoRoot, 'seshat-pwa', 'package.json'));

const COMPOSER = '[placeholder="Message Seshat..."]';
const MAX_TEXT = 400;

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

function deepFind(value, key) {
  if (value && typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) {
      if (k === key && typeof v === 'string' && v) return v;
      const hit = deepFind(v, key);
      if (hit) return hit;
    }
  }
  return null;
}

/** Read the text of the last assistant message as the page shows it. */
async function readAnswer(page) {
  return page.evaluate(() => {
    const marks = [...document.querySelectorAll('span.sr-only')].filter(
      (s) => (s.textContent || '').trim() === 'Seshat said',
    );
    const last = marks.at(-1);
    const body = last && last.nextElementSibling;
    return body ? body.innerText : null;
  });
}

/**
 * Read the answer when the page has finished to draw it: the text is not empty and stays the same
 * for one second. The page draws the last frame after the socket gets it, sometimes much later.
 */
async function readSettledAnswer(page) {
  let text = '';
  let same = 0;
  for (let i = 0; i < 40 && same < 4; i += 1) {
    await page.waitForTimeout(250);
    const now = (await readAnswer(page)) ?? '';
    same = now && now === text ? same + 1 : 0;
    text = now;
  }
  return text;
}

export async function run(config) {
  const redact = buildRedactor(config.secrets);
  const policy = buildPolicy({ allowedOrigins: config.allowedOrigins, headers: config.headers });
  const { chromium } = requirePwa('playwright');
  mkdirSync(config.outDir, { recursive: true });

  const result = {
    ok: false,
    error: null,
    session_id: null,
    trace_id: null,
    answer: null,
    screenshot: path.join(config.outDir, 'screenshot.png'),
    console_errors: [],
    page_errors: [],
    failed_requests: [],
    alerts: [],
    ws_events: {},
    ws_opened: 0,
    cookie_names: [],
    cookie_host_only: null,
    other_origins: [],
    requests_with_access_headers: 0,
    header_leaks: [],
  };
  const others = new Set();
  const wireChecks = [];
  let browser = null;
  let page = null;
  const watchdog = setTimeout(() => {
    process.stderr.write('watchdog: the run took too long, exit\n');
    process.exit(3);
  }, config.timeoutMs + 90_000);

  try {
    browser = await chromium.launch({ headless: true, args: ['--disable-dev-shm-usage'] });
    const context = await browser.newContext({
      viewport: config.viewport,
      serviceWorkers: 'block',
      acceptDownloads: false,
    });
    await context.route('**/*', async (route) => {
      const request = route.request();
      const extra = policy.headersFor(request.url());
      if (extra) {
        // route.continue() would keep the headers on a redirect that follows, also to another
        // host (Chromium does that). route.fetch() with maxRedirects 0 hands the 3xx answer to the
        // browser, which then makes the next request without them.
        result.requests_with_access_headers += 1;
        try {
          const response = await route.fetch({
            headers: { ...stripAccessHeaders(request.headers()), ...extra },
            maxRedirects: 0,
          });
          await route.fulfill({ response });
        } catch {
          await route.abort().catch(() => undefined); // a failed request must not hang the page
        }
        return;
      }
      others.add(new URL(request.url()).origin);
      await route.continue();
    });
    // A check of the wire, not of the handler. Every request, redirect hops and failed ones
    // included, is checked. No request to another origin may carry an Access header.
    context.on('request', (request) => {
      wireChecks.push(
        request
          .allHeaders()
          .catch(() => ({}))
          .then((sent) => {
            if (leaksAccessHeaders(request.url(), sent, policy)) {
              result.header_leaks.push(redact(urlForLog(request.url())));
            }
          }),
      );
    });

    page = await context.newPage();
    page.on('console', (msg) => {
      if (msg.type() !== 'error') return;
      const where = msg.location().url ? ` (${urlForLog(msg.location().url)})` : '';
      result.console_errors.push(redact(msg.text()).slice(0, MAX_TEXT) + where);
    });
    page.on('pageerror', (err) => result.page_errors.push(redact(String(err.message)).slice(0, MAX_TEXT)));
    page.on('response', (response) => {
      if (response.status() < 400) return;
      result.failed_requests.push({
        status: response.status(),
        method: response.request().method(),
        url: redact(urlForLog(response.url())),
      });
    });
    page.on('requestfailed', (request) => {
      result.failed_requests.push({
        status: 0,
        method: request.method(),
        url: redact(urlForLog(request.url())),
        failure: redact(request.failure()?.errorText ?? ''),
      });
    });

    let resolveDone;
    const done = new Promise((resolve) => (resolveDone = resolve));
    page.on('websocket', (ws) => {
      result.ws_opened += 1;
      ws.on('framereceived', ({ payload }) => {
        let frame;
        try {
          frame = JSON.parse(typeof payload === 'string' ? payload : payload.toString('utf8'));
        } catch {
          return;
        }
        const type = String(frame.type ?? 'unknown');
        result.ws_events[type] = (result.ws_events[type] ?? 0) + 1;
        if (type === 'DONE') {
          result.trace_id = result.trace_id ?? deepFind(frame, 'trace_id');
          resolveDone('DONE');
        } else if (type === 'RUN_ERROR' || type === 'CANCELLED') {
          result.error = redact(JSON.stringify(frame.data ?? {})).slice(0, MAX_TEXT);
          resolveDone(type);
        }
      });
    });

    const target = config.session ? `${config.pwaUrl}/c/${config.session}` : config.pwaUrl;
    await page.goto(target, { waitUntil: 'domcontentloaded', timeout: 60_000 });
    await page.waitForSelector(COMPOSER, { timeout: 45_000 });
    const match = /\/c\/([0-9a-fA-F-]{36})/.exec(page.url());
    result.session_id = match ? match[1] : null;
    const cookies = await context.cookies(config.pwaUrl);
    result.cookie_names = cookies.map((c) => c.name);
    // Host-only means the cookie domain is the exact host, without a leading dot. A cookie for a
    // parent domain would reach sibling hosts. Only the boolean goes out, never a domain or a value.
    const pwaHost = new URL(config.pwaUrl).hostname;
    const access = cookies.filter((c) => c.name === 'CF_Authorization');
    result.cookie_host_only = access.length ? access.every((c) => c.domain === pwaHost) : null;

    await page.fill(COMPOSER, config.message);
    await page.getByLabel('Send message').click();
    const outcome = await Promise.race([
      done,
      new Promise((resolve) => setTimeout(() => resolve('TIMEOUT'), config.timeoutMs)),
    ]);
    if (outcome === 'TIMEOUT') result.error = `no DONE frame within ${config.timeoutMs / 1000} s`;
    result.answer = redact(await readSettledAnswer(page));
    // Next.js keeps an empty role=alert element for its route announcer: skip empty ones.
    result.alerts = (await page.getByRole('alert').allInnerTexts())
      .filter((t) => t.trim())
      .map((t) => redact(t).slice(0, MAX_TEXT));
    await Promise.allSettled(wireChecks);
    if (result.header_leaks.length) result.error = 'an Access header reached another origin';
    result.ok = outcome === 'DONE' && Boolean(result.answer) && !result.header_leaks.length;

    await page.screenshot({ path: result.screenshot });
  } catch (err) {
    result.error = redact(String(err && err.message ? err.message : err)).slice(0, MAX_TEXT);
    if (page) await page.screenshot({ path: result.screenshot }).catch(() => undefined);
  } finally {
    clearTimeout(watchdog);
    if (browser) await browser.close().catch(() => undefined);
  }
  result.other_origins = [...others].sort();
  return result;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const config = await readStdin();
  const result = await run(config);
  writeFileSync(1, JSON.stringify(result) + '\n');
  process.exit(result.ok ? 0 : 1);
}
