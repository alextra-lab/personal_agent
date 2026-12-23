/**
 * Playwright e2e for FRE-1914: an approval card that the owner answered stays answered when
 * the page loads again and the server replays the request.
 *
 * The stub socket acts as the server: on an attach CONNECT it replays the request of the
 * running turn, as the real attach does. The owner answers the card. The page reloads. The
 * replay of the same request must show no card, and the stored decision must go out again.
 * The texts are invented. Run it in Chromium and in WebKit: iOS uses WebKit.
 */

import { test, expect, type Browser, type Page } from '@playwright/test';

import { TEST_SESSION, stubRest } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const REQUEST_ID = '11111111-2222-4333-8444-555555555555';
const MODAL = { name: /Tool approval required/ };

type Sent = Record<string, unknown>;

/** The attach replay of a running turn: the request, then REPLAY_COMPLETE. */
function replayFrames(expiresAt: string): Array<{ type: string } & Record<string, unknown>> {
  return [
    {
      type: 'tool_approval_request',
      seq: 896,
      trace_id: 'trace-reload',
      request_id: REQUEST_ID,
      tool: 'bash',
      args: { command: 'ls /tmp' },
      risk_level: 'medium',
      reason: 'The call matched no rule.',
      expires_at: expiresAt,
      worker: null,
      session_option: true,
    },
    { type: 'REPLAY_COMPLETE', seq: null, last_seq: 896, turn_in_flight: true },
  ];
}

/**
 * Stub REST (with a history, so that the page attaches) and the socket (as the server does).
 *
 * With `leaveOutAnswered` the stub does what the server does (FRE-1914): the replay holds no
 * request that a decision was received for. Without it the stub is a server that replays every
 * request, so that the page's own stored decision is the only guard.
 */
async function stubServer(
  page: Page,
  expiresAt: string,
  received: Sent[],
  leaveOutAnswered = false,
): Promise<void> {
  await stubRest(page);
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
    route.fulfill({
      json: [{ role: 'user', content: 'List the temporary files.', timestamp: '2026-12-23T06:20:00+00:00' }],
    }),
  );
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (ws) => {
    ws.onMessage((raw) => {
      const msg = JSON.parse(typeof raw === 'string' ? raw : raw.toString()) as Sent;
      received.push(msg);
      if (msg.type === 'CONNECT' && msg.attach === true) {
        const answered = leaveOutAnswered && decisions(received).length > 0;
        for (const frame of replayFrames(expiresAt)) {
          if (answered && frame.type === 'tool_approval_request') continue;
          ws.send(JSON.stringify(frame));
        }
      }
    });
  });
}

const decisions = (received: Sent[]) =>
  received.filter((m) => m.type === 'APPROVAL_DECISION' && m.request_id === REQUEST_ID);

const inMinutes = (n: number) => new Date(Date.now() + n * 60_000).toISOString();

test.describe('Approval card after the page loads again (FRE-1914)', () => {
  // The service worker answers the second load itself, and WebKit does not route that request.
  test.use({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });

  test('a reload and a replay of an answered request show no card and send the decision again', async ({
    page,
  }) => {
    const received: Sent[] = [];
    await stubServer(page, inMinutes(10), received);

    await page.goto(CHAT_URL);
    const modal = page.getByRole('dialog', MODAL);
    await expect(modal).toBeVisible();
    await page.getByRole('button', { name: 'Allow for this session' }).click();
    await expect(modal).toHaveCount(0);
    await expect.poll(() => decisions(received).length).toBe(1);

    await page.reload();
    // The replayed request has a stored decision: no card, and the decision goes out again.
    await expect.poll(() => decisions(received).length).toBe(2);
    await expect(modal).toHaveCount(0);
    expect(decisions(received)[1]).toEqual(decisions(received)[0]);
  });

  test('a replayed request whose time ran out while the page was away sends the stored decision', async ({
    page,
  }) => {
    const received: Sent[] = [];
    // The request expires 3 seconds after the first load. The reload comes after that.
    await stubServer(page, new Date(Date.now() + 3_000).toISOString(), received);

    await page.goto(CHAT_URL);
    await page.getByRole('button', { name: 'Allow once' }).click();
    await expect.poll(() => decisions(received).length).toBe(1);
    await page.waitForTimeout(3_500);

    await page.reload();
    await expect.poll(() => decisions(received).length).toBe(2);
    expect(decisions(received)[1]?.decision).toBe('approve');
    await expect(page.getByRole('dialog', MODAL)).toHaveCount(0);
  });

  test('a second page with its own storage shows no card for an answered request', async ({ browser }) => {
    // Two pages that do not share localStorage (the home-screen app and a Safari tab on an
    // iPhone) cannot share the decisions. Page A answers the card. Page B attaches to the same
    // turn. The server leaves the answered request out of the replay, so page B shows no card.
    const received: Sent[] = [];
    const pageOf = async (b: Browser): Promise<Page> => {
      const context = await b.newContext({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });
      const p = await context.newPage();
      await stubServer(p, inMinutes(10), received, true);
      return p;
    };
    const a = await pageOf(browser);
    await a.goto(CHAT_URL);
    await a.getByRole('button', { name: 'Allow for this session' }).click();
    await expect.poll(() => decisions(received).length).toBe(1);

    const b = await pageOf(browser);
    await b.goto(CHAT_URL);
    // Page B has attached (a second attach CONNECT) and has had time to read the replay.
    await expect.poll(() => received.filter((m) => m.type === 'CONNECT' && m.attach === true).length).toBe(2);
    await b.waitForTimeout(500);
    await expect(b.getByRole('dialog', MODAL)).toHaveCount(0);
    expect(decisions(received)).toHaveLength(1);
  });

  test('a second page with its own storage shows the card when the request is still open', async ({ browser }) => {
    // The other side of the rule: a request that nobody answered stays in the replay.
    const received: Sent[] = [];
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });
    const p = await context.newPage();
    await stubServer(p, inMinutes(10), received, true);
    await p.goto(CHAT_URL);
    await expect(p.getByRole('dialog', MODAL)).toBeVisible();
  });
});
