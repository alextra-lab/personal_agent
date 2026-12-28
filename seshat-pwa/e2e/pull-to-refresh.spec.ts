/**
 * Playwright e2e tests for the pull down at the top of a conversation (FRE-2025).
 *
 * Real touch events (CDP) at the size of an iPhone. A pull from the very top refreshes one time. A pull
 * from the middle, a scroll that arrives at the top with speed, and a drag on the outline card never do.
 * The place on the page does not change after a refresh.
 */

import { test, expect, type Locator, type Page } from '@playwright/test';
import { TEST_SESSION, serverSend } from './helpers';

const BACKEND = 'http://localhost:9000';
const LIST = 'main main';
const NOW = new Date().toISOString();
const FILLER = 'This is one piece of a long answer, so that the conversation is taller than the list. '.repeat(8);

interface Message {
  role: string;
  content: string;
  timestamp: string;
  trace_id: string;
}

function conversation(turns: number): Message[] {
  const out: Message[] = [];
  for (let i = 0; i < turns; i++) {
    out.push({ role: 'user', content: `Earlier question ${i}`, timestamp: NOW, trace_id: `trace-${i}` });
    out.push({ role: 'assistant', content: FILLER, timestamp: NOW, trace_id: `trace-${i}` });
  }
  return out;
}

const OUTLINE = Array.from({ length: 12 }, (_, i) => ({
  text: `Topic number ${i + 1}`,
  done: i % 2 === 0,
  ...(i % 2 === 0 ? { turn: `trace-${i % 6}` } : {}),
  sub: [],
}));

async function open(page: Page): Promise<{ calls: () => number; setMessages: (m: Message[]) => void }> {
  let messages = conversation(8);
  let calls = 0;
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) => {
    calls++;
    return route.fulfill({ json: messages });
  });
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}`, (route) =>
    route.fulfill({ json: { session_id: TEST_SESSION, title: 'Invented', turn_count: 8, created_at: NOW, last_active_at: NOW } }),
  );
  await page.route(`${BACKEND}/api/sessions/${TEST_SESSION}/outline`, (route) =>
    route.fulfill({ json: { items: OUTLINE } }),
  );
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (ws) => {
    ws.onMessage((raw) => {
      const msg = JSON.parse(typeof raw === 'string' ? raw : raw.toString()) as Record<string, unknown>;
      if (msg.type === 'CONNECT' && msg.attach === true) {
        serverSend(ws, { type: 'REPLAY_COMPLETE', seq: null, last_seq: 0, turn_in_flight: false });
      }
    });
  });
  await page.goto(`/c/${TEST_SESSION}`);
  await expect(page.getByText('Earlier question 7', { exact: true })).toBeAttached();
  // The owner reads from the end, as on opening. Let the first reads end.
  await page.waitForTimeout(500);
  return { calls: () => calls, setMessages: (m) => (messages = m) };
}

const list = (page: Page) => page.locator(LIST);

/** One finger from a point by a distance, with real touch events (CDP). */
async function drag(page: Page, x: number, y: number, dx: number, dy: number): Promise<void> {
  const cdp = await page.context().newCDPSession(page);
  const steps = 12;
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
  for (let i = 1; i <= steps; i++) {
    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchMove',
      touchPoints: [{ x: x + (dx * i) / steps, y: y + (dy * i) / steps }],
    });
    await page.waitForTimeout(16);
  }
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await cdp.detach();
}

/** Pull down by `dy` and keep the finger there. Returns the sign's opacity now, and then lets go. */
async function signOpacityWhileHolding(page: Page, dy: number): Promise<number> {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: 195, y: 250 }] });
  for (let i = 1; i <= 10; i++) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: 195, y: 250 + (dy * i) / 10 }] });
    await page.waitForTimeout(16);
  }
  const opacity = Number(await page.getByTestId('pull-sign').evaluate((el) => (el as HTMLElement).style.opacity));
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await cdp.detach();
  return opacity;
}

const scrollTopOf = (loc: Locator) => loc.evaluate((el) => el.scrollTop);

/** Put the list at a place and let every scroll event end, as when the finger rests. */
async function placeAt(page: Page, top: number): Promise<void> {
  await list(page).evaluate((el, t) => (el.scrollTop = t), top);
  await page.waitForTimeout(400);
}

test.describe('Pull down at the top (FRE-2025)', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('a pull from the very top refreshes one time, shows a line, and keeps the place', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 0);
    const firstQuestion = page.getByText('Earlier question 0', { exact: true });
    const topBefore = (await firstQuestion.boundingBox())!.y;
    const before = server.calls();

    await drag(page, 195, 250, 0, 140);

    await expect.poll(() => server.calls()).toBe(before + 1);
    await expect(page.getByTestId('refresh-notice')).toHaveText(/^Up to date, \d\d:\d\d$/);
    expect(await scrollTopOf(list(page))).toBe(0);
    expect((await firstQuestion.boundingBox())!.y).toBe(topBefore);
    // The line goes after three seconds.
    await expect(page.getByTestId('refresh-notice')).toHaveCount(0, { timeout: 5000 });
  });

  test('a new message on the server shows as "1 new message", with a tap to the end, and the place stays', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 0);
    const firstQuestion = page.getByText('Earlier question 0', { exact: true });
    const topBefore = (await firstQuestion.boundingBox())!.y;
    server.setMessages([...conversation(8), { role: 'user', content: 'Asked elsewhere', timestamp: NOW, trace_id: 'trace-x' }]);

    await drag(page, 195, 250, 0, 140);

    await expect(page.getByTestId('refresh-notice')).toHaveText('1 new message');
    await expect(page.getByText('Asked elsewhere', { exact: true })).toHaveCount(1);
    expect(await scrollTopOf(list(page))).toBe(0);
    expect((await firstQuestion.boundingBox())!.y).toBe(topBefore);
    await page.getByTestId('refresh-notice').tap();
    await expect(page.getByText('Asked elsewhere', { exact: true })).toBeInViewport();
  });

  test('a sign follows the finger while it pulls', async ({ page }) => {
    await open(page);
    await placeAt(page, 0);
    expect(await signOpacityWhileHolding(page, 100)).toBeGreaterThan(0.9);
  });

  test('the sign turns long enough to see, the line stands at the top, and a second pull works', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 0);
    const before = server.calls();
    for (const n of [1, 2]) {
      await drag(page, 195, 250, 0, 140);
      await expect.poll(() => server.calls()).toBe(before + n);
      // The answer of the server is here, and the sign still turns.
      await expect(page.getByTestId('pull-sign')).toHaveAttribute('data-state', 'refreshing');
      await expect(page.getByTestId('pull-sign')).toHaveAttribute('data-state', 'idle');
      const line = (await page.getByTestId('refresh-notice').boundingBox())!;
      expect(line.y - (await list(page).boundingBox())!.y).toBeLessThan(40);
    }
  });

  test('a shorter pull does nothing', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 0);
    const before = server.calls();
    await drag(page, 195, 250, 0, 50);
    await page.waitForTimeout(500);
    expect(server.calls()).toBe(before);
  });

  test('a pull from the middle does not refresh: it is a scroll', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 800);
    const before = server.calls();
    await drag(page, 195, 250, 0, 140);
    await page.waitForTimeout(600);
    expect(server.calls()).toBe(before);
    expect(await scrollTopOf(list(page))).toBeLessThan(800);
  });

  test('a scroll that arrives at the top with speed does not refresh', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 400);
    const before = server.calls();
    // The list arrives at the top, and a finger goes down at once and pulls.
    await list(page).evaluate((el) => el.scrollTo({ top: 0 }));
    await drag(page, 195, 250, 0, 140);
    await page.waitForTimeout(600);
    expect(server.calls()).toBe(before);
  });

  test('a drag on the outline card never refreshes', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 0);
    await page.getByRole('button', { name: 'Outline', exact: true }).tap();
    const card = page.getByTestId('outline-card');
    await expect(card).toBeVisible();
    const box = (await card.boundingBox())!;
    const before = server.calls();
    await drag(page, box.x + box.width / 2, box.y + 20, 0, 160);
    await drag(page, box.x + box.width / 2, box.y + 20, 0, 160);
    await page.waitForTimeout(600);
    expect(server.calls()).toBe(before);
    await expect(page.getByTestId('refresh-notice')).toHaveCount(0);
  });

  test('the drawer has a Refresh entry for a keyboard or a mouse', async ({ page }) => {
    const server = await open(page);
    const before = server.calls();
    await page.getByRole('button', { name: 'Open session list' }).tap();
    await page.getByRole('button', { name: 'Refresh this conversation' }).tap();
    await expect.poll(() => server.calls()).toBe(before + 1);
    await expect(page.getByTestId('refresh-notice')).toHaveText(/^Up to date, \d\d:\d\d$/);
  });

  test('the list keeps overscroll-behavior-y: contain', async ({ page }) => {
    await open(page);
    expect(await list(page).evaluate((el) => getComputedStyle(el).overscrollBehaviorY)).toBe('contain');
  });
});

test.describe('Reduced motion (FRE-2025)', () => {
  test.use({
    viewport: { width: 390, height: 844 },
    hasTouch: true,
    isMobile: true,
    contextOptions: { reducedMotion: 'reduce' },
  });

  test('no moving sign, only the line', async ({ page }) => {
    const server = await open(page);
    await placeAt(page, 0);
    const before = server.calls();
    await drag(page, 195, 250, 0, 140);
    await expect.poll(() => server.calls()).toBe(before + 1);
    await expect(page.getByTestId('refresh-notice')).toHaveText(/^Up to date, \d\d:\d\d$/);
    await page.waitForTimeout(3200);
    await placeAt(page, 0);
    expect(await signOpacityWhileHolding(page, 100)).toBe(0);
  });
});
