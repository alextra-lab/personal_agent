/**
 * Playwright e2e tests for the outline tab (FRE-2015).
 *
 * The tab sticks out at the right edge, just below the header. The owner's condition: it must not
 * get in the way of page controls or of navigation. Each point of that condition has a test here,
 * on a phone at 390x844 with touch, and a look at 844x390 (landscape). jsdom has no layout, so all
 * of this runs in a real browser against a stubbed backend.
 *
 * What a headless browser cannot prove: the real iOS edge swipe (back and forward), the real iOS
 * keyboard and the real long-press selection. The tests prove the cause that a page could set:
 * no touch or pointer handler, no touch-action, no prevented default, and a place in the list
 * where a scroll reaches the list.
 */

import { test, expect, type Page, type WebSocketRoute } from '@playwright/test';
import { TEST_SESSION, stubRest, serverSend } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const LIST = 'main main';

const OUTLINE = [
  {
    text: 'The pyramids',
    done: false,
    sub: [
      { text: 'How the blocks were moved', done: true },
      { text: 'Who the workers were', done: false },
    ],
  },
  { text: 'Religion', done: true, sub: [] },
  { text: 'Writing and the scribes', done: false, sub: [] },
];

const FILLER =
  'This is one piece of a long answer. It holds a few sentences, so that the conversation is ' +
  'taller than the list, and a scroll has somewhere to go.\n\n';

const TABLE = [
  '| Route | Carrier | Outbound | Return | Stops | Price |',
  '|-------|---------|----------|--------|-------|-------|',
  '| AAA-BBB | ExampleAirOne | 2026-11-02T08:15:00+01:00 | 2026-11-16T17:40:00+01:00 | nonstop | $554 |',
  '| AAA-CCC | ExampleAirTwo | 2026-11-03T09:30:00+01:00 | 2026-11-17T19:05:00+01:00 | onestop | $506 |',
].join('\n');

interface Opened {
  ws: Promise<WebSocketRoute>;
}

/** Open the conversation with a history, the outline of the server (or none), and a stubbed socket. */
async function open(
  page: Page,
  options: { outline?: unknown[] | null; approval?: boolean; turns?: number } = {},
): Promise<Opened> {
  const { outline = OUTLINE, approval = false, turns = 8 } = options;
  const now = new Date().toISOString();
  const messages: { role: string; content: string; timestamp: string; trace_id?: string }[] = [];
  for (let i = 0; i < turns; i++) {
    messages.push({ role: 'user', content: `Earlier question ${i}`, timestamp: now });
    messages.push({
      role: 'assistant',
      content: FILLER.repeat(3) + (i === 2 ? `\n${TABLE}\n` : ''),
      timestamp: now,
      trace_id: `trace-${i}`,
    });
  }
  await stubRest(page);
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
    route.fulfill({ json: messages }),
  );
  await page.route(`${BACKEND}/api/sessions/${TEST_SESSION}/outline`, (route) =>
    outline === null
      ? route.fulfill({ status: 404, body: 'not found' })
      : route.fulfill({ json: { items: outline } }),
  );
  let resolveWs!: (ws: WebSocketRoute) => void;
  const ws = new Promise<WebSocketRoute>((r) => (resolveWs = r));
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (route) => {
    resolveWs(route);
    route.onMessage((raw) => {
      const msg = JSON.parse(typeof raw === 'string' ? raw : raw.toString()) as Record<string, unknown>;
      if (msg.type === 'CONNECT' && msg.attach === true) {
        if (approval) {
          serverSend(route, {
            type: 'tool_approval_request',
            seq: 5,
            trace_id: 'trace-approval',
            request_id: '11111111-2222-4333-8444-555555555555',
            tool: 'bash',
            args: { command: 'ls /tmp' },
            risk_level: 'medium',
            reason: 'The call matched no rule.',
            expires_at: new Date(Date.now() + 600_000).toISOString(),
            worker: null,
            session_option: true,
          });
        }
        serverSend(route, { type: 'REPLAY_COMPLETE', seq: null, last_seq: approval ? 5 : 0, turn_in_flight: approval });
      }
    });
  });
  await page.goto(CHAT_URL);
  await page.locator(LIST).waitFor();
  return { ws };
}

const tabOf = (page: Page) => page.getByRole('button', { name: 'Outline', exact: true });

async function box(page: Page, selector: string) {
  const b = await page.locator(selector).first().boundingBox();
  expect(b, selector).not.toBeNull();
  return b!;
}

/**
 * Drag one finger from a point by a distance, with real touch events (CDP). A browser turns this
 * into a scroll of the nearest scrollable box under the finger, as a phone does.
 */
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
}

function overlap(a: { x: number; y: number; width: number; height: number }, b: typeof a): boolean {
  return a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
}

test.describe('Outline tab, phone 390x844 with touch (FRE-2015)', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('no outline, no tab; an outline event brings it; an empty event takes it away', async ({ page }) => {
    const { ws } = await open(page, { outline: null });
    await expect(tabOf(page)).toHaveCount(0);
    const route = await ws;
    serverSend(route, {
      type: 'STATE_DELTA',
      seq: null,
      data: { key: 'outline', value: { items: OUTLINE } },
    });
    await expect(tabOf(page)).toHaveCount(1);
    serverSend(route, { type: 'STATE_DELTA', seq: null, data: { key: 'outline', value: { items: null } } });
    await expect(tabOf(page)).toHaveCount(0);
  });

  test('9: a real button named Outline; aria-expanded; a tap opens; Escape closes; focus returns', async ({
    page,
  }) => {
    await open(page);
    const tab = tabOf(page);
    await expect(tab).toHaveAttribute('aria-expanded', 'false');
    await tab.tap();
    await expect(tab).toHaveAttribute('aria-expanded', 'true');
    const card = page.getByTestId('outline-card');
    await expect(card).toContainText('1.The pyramids');
    await expect(card).toContainText('1.1How the blocks were moved');
    await expect(card).toContainText('3.Writing and the scribes');
    await page.keyboard.press('Escape');
    await expect(card).toHaveCount(0);
    await expect(tab).toHaveAttribute('aria-expanded', 'false');
    await expect(tab).toBeFocused();
    // A tap on the tab again, and a tap outside, both close it.
    await tab.tap();
    await expect(card).toBeVisible();
    await tab.tap();
    await expect(card).toHaveCount(0);
    await tab.tap();
    await page.touchscreen.tap(60, 500);
    await expect(card).toHaveCount(0);
  });

  test('1: tap only. No handler, no touch-action, no prevented default, a swipe on it opens nothing', async ({
    page,
  }) => {
    await open(page);
    const tab = tabOf(page);
    const facts = await tab.evaluate((el) => {
      const styles: string[] = [];
      for (let n: Element | null = el; n; n = n.parentElement) {
        styles.push(getComputedStyle(n).touchAction);
      }
      const prevented: boolean[] = [];
      for (const type of ['touchstart', 'touchmove', 'touchend', 'pointerdown', 'pointermove', 'pointerup']) {
        const e = new Event(type, { bubbles: true, cancelable: true });
        el.dispatchEvent(e);
        prevented.push(e.defaultPrevented);
      }
      return { styles, prevented, html: el.outerHTML };
    });
    expect(new Set(facts.styles)).toEqual(new Set(['auto']));
    expect(facts.prevented.every((p) => !p)).toBe(true);
    expect(facts.html).not.toMatch(/touch-action|ontouch|onpointer/i);

    // A horizontal swipe that starts on the tab (an edge swipe) does not open the card.
    const b = (await tab.boundingBox())!;
    const cdp = await page.context().newCDPSession(page);
    const x = b.x + b.width - 6;
    const y = b.y + b.height / 2;
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    for (let i = 1; i <= 6; i++) {
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: x - i * 25, y }] });
    }
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await expect(tab).toHaveAttribute('aria-expanded', 'false');
  });

  test('2: a vertical scroll that starts on the tab scrolls the conversation', async ({ page }) => {
    await open(page);
    const list = page.locator(LIST);
    await list.evaluate((el) => (el.scrollTop = el.scrollHeight));
    const before = await list.evaluate((el) => el.scrollTop);
    expect(before).toBeGreaterThan(500);
    const b = (await tabOf(page).boundingBox())!;
    // The finger starts on the tab and moves down: the list goes up.
    await drag(page, b.x + b.width - 6, b.y + b.height / 2 - 10, 0, 250);
    await expect.poll(() => list.evaluate((el) => el.scrollTop)).toBeLessThan(before - 150);
    await expect(tabOf(page)).toHaveAttribute('aria-expanded', 'false');
  });

  test('2 (control): the same gesture away from the tab scrolls the conversation', async ({ page }) => {
    await open(page);
    const list = page.locator(LIST);
    await list.evaluate((el) => (el.scrollTop = el.scrollHeight));
    const before = await list.evaluate((el) => el.scrollTop);
    await drag(page, 200, 300, 0, 250);
    await expect.poll(() => list.evaluate((el) => el.scrollTop)).toBeLessThan(before - 150);
  });

  test('3: the touch area stays 8 px or more away from the plus button and out of the header', async ({
    page,
  }) => {
    await open(page);
    const tab = (await tabOf(page).boundingBox())!;
    const plus = (await page.getByLabel('New conversation').boundingBox())!;
    const list = (await page.locator(LIST).boundingBox())!;
    expect(tab.y).toBeGreaterThanOrEqual(plus.y + plus.height + 8);
    expect(tab.y).toBeGreaterThanOrEqual(list.y + 8);
    // The button is the touch area, and it sits at the right edge.
    expect(tab.width).toBeLessThanOrEqual(34);
    expect(tab.x + tab.width).toBeLessThanOrEqual(390);
    // No control of the header meets the tab or the open card.
    await tabOf(page).tap();
    const card = (await page.getByTestId('outline-card').boundingBox())!;
    const header = page.locator('header button');
    for (let i = 0; i < (await header.count()); i++) {
      const h = (await header.nth(i).boundingBox())!;
      expect(overlap(h, tab), `header button ${i} and the tab`).toBe(false);
      expect(overlap(h, card), `header button ${i} and the card`).toBe(false);
    }
    expect(card.height).toBeLessThanOrEqual(844 * 0.6 + 1);
  });

  test('4: a wide table scrolls to its end, and its last column is readable', async ({ page }) => {
    await open(page);
    const list = page.locator(LIST);
    const table = list.locator('table').first();
    await table.waitFor();
    // Bring the table to the middle of the list, below the tab.
    await table.evaluate((el) => el.scrollIntoView({ block: 'center' }));
    const wrap = table.locator('xpath=..');
    const t = (await wrap.boundingBox())!;
    for (let i = 0; i < 4; i++) await drag(page, 300, t.y + t.height / 2, -250, 0);
    await expect
      .poll(() => wrap.evaluate((el) => Math.round(el.scrollWidth - el.clientWidth - el.scrollLeft)))
      .toBeLessThanOrEqual(1);
    const last = table.locator('tr').nth(1).locator('td').last();
    const lb = (await last.boundingBox())!;
    expect(lb.x + lb.width).toBeLessThanOrEqual(390 - 16 + 1); // the 16 px margin of the answer text
    // At that place, the point on the last cell is the cell, not the tab.
    const hit = await page.evaluate(
      ([x, y]) => document.elementFromPoint(x, y)?.closest('[data-testid="outline-tab"]') !== null,
      [lb.x + lb.width - 4, lb.y + lb.height / 2],
    );
    expect(hit).toBe(false);
  });

  test('5: a text selection survives a tap on the tab, and the text near the right edge takes the pointer', async ({
    page,
  }) => {
    await open(page);
    const list = page.locator(LIST);
    await list.evaluate((el) => (el.scrollTop = 600));
    const selected = await page.evaluate(() => {
      const p = Array.from(document.querySelectorAll('main main p')).find((n) => n.textContent?.includes('one piece'));
      const node = p!.firstChild!;
      const range = document.createRange();
      range.setStart(node, 5);
      range.setEnd(node, 40);
      const sel = window.getSelection()!;
      sel.removeAllRanges();
      sel.addRange(range);
      return sel.toString();
    });
    expect(selected.length).toBeGreaterThan(10);
    await tabOf(page).tap();
    await expect(page.getByTestId('outline-card')).toBeVisible();
    expect(await page.evaluate(() => window.getSelection()!.toString())).toBe(selected);
    // Below the tab zone, the right edge of the text is text, not the tab.
    const tab = (await tabOf(page).boundingBox())!;
    await page.keyboard.press('Escape');
    const owner = await page.evaluate(
      (y) => document.elementFromPoint(370, y)?.closest('[data-testid="outline-tab"]') !== null,
      tab.y + tab.height + 20,
    );
    expect(owner).toBe(false);
    // The tab owns no text: it has no user-select rule that would hide the text under it.
    expect(await tabOf(page).evaluate((el) => getComputedStyle(el).userSelect)).not.toBe('all');
  });

  test('6: the drawer hides the tab; an approval card lies above it; the tab never reaches the composer', async ({
    page,
  }) => {
    await open(page);
    await page.getByLabel('Open session list').tap();
    await expect(tabOf(page)).toHaveCount(0);
    await page.getByLabel('Close session list').tap();
    await expect(tabOf(page)).toHaveCount(1);

    const composer = (await page.getByTestId('composer-container').boundingBox())!;
    const list = (await page.locator(LIST).boundingBox())!;
    const tab = (await tabOf(page).boundingBox())!;
    expect(tab.y + tab.height).toBeLessThanOrEqual(list.y + list.height);
    expect(overlap(tab, composer)).toBe(false);
    await tabOf(page).tap();
    const card = (await page.getByTestId('outline-card').boundingBox())!;
    expect(card.y + card.height).toBeLessThanOrEqual(composer.y);
    expect(overlap(card, composer)).toBe(false);
  });

  test('6: an approval card lies above the tab', async ({ page }) => {
    await open(page, { approval: true });
    const modal = page.getByRole('dialog', { name: /Tool approval required/ });
    await expect(modal).toBeVisible();
    const tab = (await tabOf(page).boundingBox())!;
    const top = await page.evaluate(
      ([x, y]) => {
        const el = document.elementFromPoint(x, y);
        return {
          inModal: el?.closest('[role="dialog"]') !== null,
          isTab: el?.closest('[data-testid="outline-tab"]') !== null,
        };
      },
      [tab.x + tab.width - 6, tab.y + tab.height / 2],
    );
    expect(top.isTab).toBe(false);
    expect(top.inModal).toBe(true);
  });

  test('7: the tab and the card do not meet the jump-to-end button', async ({ page }) => {
    await open(page);
    const list = page.locator(LIST);
    await list.evaluate((el) => (el.scrollTop = 0));
    const jump = page.getByLabel('Scroll to the end');
    await expect(jump).toBeVisible();
    const j = (await jump.boundingBox())!;
    const tab = (await tabOf(page).boundingBox())!;
    expect(overlap(j, tab)).toBe(false);
    await tabOf(page).tap();
    expect(overlap(j, (await page.getByTestId('outline-card').boundingBox())!)).toBe(false);
  });

  test('nothing in the conversation moves when the card opens or closes', async ({ page }) => {
    await open(page);
    const list = page.locator(LIST);
    await list.evaluate((el) => (el.scrollTop = 700));
    const read = () =>
      list.evaluate((el) => ({
        top: el.scrollTop,
        height: el.scrollHeight,
        first: (el.querySelector('p')!.getBoundingClientRect().top),
      }));
    const before = await read();
    await tabOf(page).tap();
    await expect(page.getByTestId('outline-card')).toBeVisible();
    expect(await read()).toEqual(before);
    await page.keyboard.press('Escape');
    expect(await read()).toEqual(before);
  });

  test('the card lies on the screen without a scroll of the page, and shots for the report', async ({ page }) => {
    await open(page);
    const dir = process.env.OUTLINE_SHOTS_DIR;
    if (dir) await page.screenshot({ path: `${dir}/outline-tab-closed.png` });
    await tabOf(page).tap();
    await expect(page.getByTestId('outline-card')).toBeVisible();
    if (dir) await page.screenshot({ path: `${dir}/outline-tab-open.png` });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  });
});

test.describe('Outline tab, landscape 844x390 with a right safe area (FRE-2015)', () => {
  test.use({ viewport: { width: 844, height: 390 }, hasTouch: true, isMobile: true });

  test('8: the tab and the card stay inside the right safe area, and the card fits the list', async ({ page }) => {
    await open(page);
    await page.addStyleTag({ content: ':root { --safe-right: 47px !important; }' });
    const tab = tabOf(page);
    const closed = (await tab.boundingBox())!;
    expect(closed.x + closed.width).toBeLessThanOrEqual(844 - 47 + 0.5);
    await tab.tap();
    const card = page.getByTestId('outline-card');
    await expect(card).toBeVisible();
    const c = (await card.boundingBox())!;
    expect(c.x + c.width).toBeLessThanOrEqual(844 - 47 + 0.5);
    const pulled = (await tab.boundingBox())!;
    expect(pulled.x + pulled.width).toBeLessThanOrEqual(c.x + 0.5); // the tab moved to the left edge of the card
    const list = (await page.locator(LIST).boundingBox())!;
    const composer = (await page.getByTestId('composer-container').boundingBox())!;
    expect(c.y).toBeGreaterThanOrEqual(list.y);
    expect(c.y + c.height).toBeLessThanOrEqual(390);
    expect(overlap(c, composer) ? 'the card covers the composer' : 'clear').toBe('clear');
    const dir = process.env.OUTLINE_SHOTS_DIR;
    if (dir) await page.screenshot({ path: `${dir}/outline-tab-landscape-open.png` });
  });

  test('a long outline scrolls inside the card, so that the last item can be reached', async ({ page }) => {
    const many = Array.from({ length: 12 }, (_, i) => ({ text: `Topic number ${i + 1}`, done: false, sub: [] }));
    await open(page, { outline: many });
    await tabOf(page).tap();
    const card = page.getByTestId('outline-card');
    await expect(card).toBeVisible();
    const list = (await page.locator(LIST).boundingBox())!;
    const c = (await card.boundingBox())!;
    expect(c.y + c.height).toBeLessThanOrEqual(list.y + list.height + 0.5);
    await card.evaluate((el) => (el.scrollTop = el.scrollHeight));
    const last = (await card.getByText('Topic number 12').boundingBox())!;
    expect(last.y + last.height).toBeLessThanOrEqual(c.y + c.height);
  });
});
