/**
 * Playwright e2e tests for the jump of the outline (FRE-2024).
 *
 * A tap on a covered item goes to the question where its subject began. Scrolling a long list and
 * tapping an item must not disturb each other. jsdom has no layout and no touch scroll, so all of
 * this runs in a real browser at the size of an iPhone, with real touch events (CDP) in Chromium.
 *
 * What a headless browser cannot prove: the real iOS momentum scroll (a tap during the roll only
 * stops it, and the system sends no click), and the real iOS edge swipe. WebKit has no API for a
 * touch drag, and a synthetic TouchEvent never scrolls, so the drag tests run in Chromium only. The
 * WebKit run (E2E_WEBKIT=1) checks the CSS that the drag relies on, the tap, and the wheel at both
 * ends of the list, which uses the same scroll chaining rule.
 */

import { test, expect, type Locator, type Page, type WebSocketRoute } from '@playwright/test';
import { TEST_SESSION, sendChatMessage, serverSend, stubRest } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const LIST = 'main main';
const TURNS = 12;

const FILLER =
  'This is one piece of a long answer. It holds a few sentences, so that the conversation is ' +
  'taller than the list, and a scroll has somewhere to go.\n\n';

interface Item {
  text: string;
  done: boolean;
  turn?: string;
  sub: { text: string; done: boolean; turn?: string }[];
}

/** 30 topics. Two of three are covered, each with a link to one of the twelve turns. */
function longOutline(): Item[] {
  return Array.from({ length: 30 }, (_, i) => ({
    text: `Topic number ${i + 1}`,
    done: i % 3 !== 0,
    ...(i % 3 !== 0 ? { turn: `trace-${i % TURNS}` } : {}),
    sub: [],
  }));
}

const SMALL: Item[] = [
  {
    text: 'The pyramids',
    done: false,
    sub: [
      { text: 'How the blocks were moved', done: true, turn: 'trace-2' },
      { text: 'Who the workers were', done: false },
    ],
  },
  { text: 'Religion', done: true, turn: 'trace-4', sub: [] },
  { text: 'Writing and the scribes', done: false, sub: [] },
];

interface Opened {
  connections: WebSocketRoute[];
}

async function open(
  page: Page,
  options: { outline?: Item[]; questionTraces?: boolean } = {},
): Promise<Opened> {
  const { outline = longOutline(), questionTraces = false } = options;
  const now = new Date().toISOString();
  const messages: { role: string; content: string; timestamp: string; trace_id?: string }[] = [];
  for (let i = 0; i < TURNS; i++) {
    messages.push({
      role: 'user',
      content: `Earlier question ${i}`,
      timestamp: now,
      ...(questionTraces ? { trace_id: `trace-${i}` } : {}),
    });
    messages.push({
      role: 'assistant',
      content: FILLER.repeat(3),
      timestamp: now,
      trace_id: `trace-${i}`,
    });
  }
  await stubRest(page);
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
    route.fulfill({ json: messages }),
  );
  await page.route(`${BACKEND}/api/sessions/${TEST_SESSION}/outline`, (route) =>
    route.fulfill({ json: { items: outline } }),
  );
  const connections: WebSocketRoute[] = [];
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (ws) => {
    ws.onMessage((raw) => {
      const msg = JSON.parse(typeof raw === 'string' ? raw : raw.toString()) as Record<string, unknown>;
      if (msg.type === 'CONNECT' && msg.attach === true) {
        serverSend(ws, { type: 'REPLAY_COMPLETE', seq: null, last_seq: 0, turn_in_flight: false });
      }
    });
    connections.push(ws);
  });
  await page.goto(CHAT_URL);
  await page.locator(LIST).waitFor();
  await expect(page.getByText('Earlier question 0').first()).toBeAttached();
  return { connections };
}

const tabOf = (page: Page) => page.getByRole('button', { name: 'Outline', exact: true });
const card = (page: Page) => page.getByTestId('outline-card');
const list = (page: Page) => page.locator(LIST);
const scrollTopOf = (loc: Locator) => loc.evaluate((el) => el.scrollTop);

/**
 * Wait until a box stops scrolling. A tap on a box that still rolls only stops the roll and sends no
 * click, as on a phone, so a test that taps after a drag waits for the roll to end first.
 */
async function settled(loc: Locator): Promise<void> {
  let last = -1;
  for (let i = 0; i < 50; i++) {
    const now = await scrollTopOf(loc);
    if (now === last) return;
    last = now;
    await loc.page().waitForTimeout(120);
  }
}

/** One finger from a point by a distance, with real touch events (CDP): the browser scrolls what is under it. */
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

/** The middle of the first tappable row that is fully inside the card. */
async function rowPoint(page: Page): Promise<{ x: number; y: number }> {
  const c = (await card(page).boundingBox())!;
  const rows = page.getByTestId('outline-jump');
  for (let i = 0; i < (await rows.count()); i++) {
    const b = (await rows.nth(i).boundingBox())!;
    if (b.y >= c.y + 4 && b.y + b.height <= c.y + c.height - 4) {
      return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
    }
  }
  throw new Error('no tappable row inside the card');
}

/** The question `Earlier question n`, as the message row that holds it. */
const question = (page: Page, n: number) =>
  page.locator('[data-message-id]').filter({ has: page.getByText(`Earlier question ${n}`, { exact: true }) });

/** The tappable row of topic `n` (not topic 30 for 3). */
const jumpRow = (page: Page, n: number) =>
  page.getByTestId('outline-jump').filter({ hasText: new RegExp(`Topic number ${n}(?!\\d)`) });

async function openCard(page: Page): Promise<void> {
  await tabOf(page).tap();
  await expect(card(page)).toBeVisible();
}

test.describe('Outline jump, iPhone size with touch (FRE-2024)', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('a tap on a covered item puts its question at the top, closes the card and highlights it', async ({
    page,
  }) => {
    await open(page);
    await list(page).evaluate((el) => (el.scrollTop = el.scrollHeight));
    await openCard(page);
    // Topic 3 is covered, with a link to turn 2 (the third question).
    await jumpRow(page, 3).tap();
    await expect(card(page)).toHaveCount(0);
    const q = question(page, 2);
    await expect(q).toHaveClass(/outline-flash/);
    const l = (await list(page).boundingBox())!;
    const b = (await q.boundingBox())!;
    expect(Math.abs(b.y - l.y)).toBeLessThanOrEqual(2); // the question stands at the top
    expect(await page.evaluate(() => document.activeElement?.textContent)).toContain('Earlier question 2');
    // An open item does nothing.
    const before = await scrollTopOf(list(page));
    await openCard(page);
    await page.getByText('Topic number 1', { exact: true }).tap();
    await expect(card(page)).toBeVisible();
    expect(await scrollTopOf(list(page))).toBe(before);
  });

  test('the question is found also when the stored question carries its trace id', async ({ page }) => {
    await open(page, { questionTraces: true });
    await openCard(page);
    await jumpRow(page, 6).tap();
    await expect(question(page, 5)).toHaveClass(/outline-flash/);
  });

  test('a tappable row is 40 px high or more, and the number and the text are both the target', async ({
    page,
  }) => {
    await open(page);
    await openCard(page);
    const rows = page.getByTestId('outline-jump');
    for (let i = 0; i < 6; i++) {
      const b = (await rows.nth(i).boundingBox())!;
      expect(b.height).toBeGreaterThanOrEqual(40);
    }
    // A tap on the number, not on the text, jumps as well.
    const row = jumpRow(page, 5);
    const b = (await row.boundingBox())!;
    await page.touchscreen.tap(b.x + 8, b.y + b.height / 2);
    await expect(card(page)).toHaveCount(0);
    await expect(question(page, 4)).toHaveClass(/outline-flash/);
  });

  test.describe('a drag on a long list', () => {
    test('scrolls the card, never jumps, and never moves the conversation: in the middle and at both ends', async ({
      page,
      browserName,
    }) => {
      test.skip(browserName !== 'chromium', 'WebKit has no touch drag; see the WebKit run');
      await open(page);
      await list(page).evaluate((el) => (el.scrollTop = 1200));
      const conversation = await scrollTopOf(list(page));
      await openCard(page);
      const scroller = card(page);
      expect(await scroller.evaluate((el) => el.scrollHeight > el.clientHeight + 100)).toBe(true);

      const noJump = async () => {
        await expect(card(page)).toBeVisible();
        expect(await scrollTopOf(list(page))).toBe(conversation);
        await expect(page.locator('.outline-flash')).toHaveCount(0);
      };

      // Control of the instrument: the same drag OFF the card moves the conversation.
      await page.keyboard.press('Escape');
      await drag(page, 120, 400, 0, 150);
      await expect.poll(() => scrollTopOf(list(page))).toBeLessThan(conversation - 50);
      await settled(list(page));
      await list(page).evaluate((el, top) => (el.scrollTop = top), conversation);
      await openCard(page);

      // The top end: the card is at 0 and the finger pulls down.
      expect(await scrollTopOf(scroller)).toBe(0);
      let p = await rowPoint(page);
      await drag(page, p.x, p.y, 0, 160);
      expect(await scrollTopOf(scroller)).toBe(0);
      await noJump();

      // The middle: the finger moves up, the card scrolls.
      p = await rowPoint(page);
      await drag(page, p.x, p.y, 0, -170);
      await expect.poll(() => scrollTopOf(scroller)).toBeGreaterThan(60);
      await noJump();

      // The bottom end: the finger keeps moving up at the end of the card.
      await scroller.evaluate((el) => (el.scrollTop = el.scrollHeight));
      const end = await scrollTopOf(scroller);
      p = await rowPoint(page);
      await drag(page, p.x, p.y, 0, -170);
      expect(await scrollTopOf(scroller)).toBe(end);
      await noJump();
      // And back up, from the end.
      p = await rowPoint(page);
      await drag(page, p.x, p.y, 0, 170);
      await expect.poll(() => scrollTopOf(scroller)).toBeLessThan(end - 60);
      await noJump();
    });

    test('a tap after the drag jumps, and a tap needs no scroll first', async ({ page, browserName }) => {
      test.skip(browserName !== 'chromium', 'WebKit has no touch drag');
      await open(page);
      await openCard(page);
      const p = await rowPoint(page);
      await drag(page, p.x, p.y, 0, -120);
      await expect(card(page)).toBeVisible();
      await settled(card(page));
      const row = await rowPoint(page);
      await page.touchscreen.tap(row.x, row.y);
      await expect(card(page)).toHaveCount(0);
      await expect(page.locator('.outline-flash')).toHaveCount(1);
    });
  });

  test.describe('a drag on a short list', () => {
    test('never moves the conversation, and the same drag with the old style does (control)', async ({
      page,
      browserName,
    }) => {
      test.skip(browserName !== 'chromium', 'WebKit has no touch drag; see the WebKit run');
      await open(page, { outline: SMALL });
      await list(page).evaluate((el) => (el.scrollTop = 1200));
      const conversation = await scrollTopOf(list(page));
      await openCard(page);
      const scroller = card(page);
      expect(await scroller.evaluate((el) => el.scrollHeight <= el.clientHeight)).toBe(true);
      const p = await rowPoint(page);
      for (const dy of [160, -160]) {
        await drag(page, p.x, p.y, 0, dy);
        expect(await scrollTopOf(list(page))).toBe(conversation);
        await expect(card(page)).toBeVisible();
        await expect(page.locator('.outline-flash')).toHaveCount(0);
      }
      // Control of the instrument: with no rule at all, the same drag chains to the conversation. (In
      // Chromium `overscroll-behavior: contain` alone holds a short card; the ticket reports that it
      // does not in WebKit, which this host cannot drag. `touch-action: none` holds in both.)
      await scroller.evaluate((el) => {
        el.style.touchAction = 'auto';
        el.style.overscrollBehavior = 'auto';
      });
      await drag(page, p.x, p.y, 0, 160);
      await expect.poll(() => scrollTopOf(list(page))).toBeLessThan(conversation - 50);
    });
  });

  test('a short card holds touch-action none and overscroll contain, the rule that its drag relies on', async ({
    page,
  }) => {
    await open(page, { outline: SMALL });
    await openCard(page);
    const short = await card(page).evaluate((el) => {
      const s = getComputedStyle(el);
      return { touchAction: s.touchAction, overscroll: s.overscrollBehaviorY };
    });
    expect(short).toEqual({ touchAction: 'none', overscroll: 'contain' });
  });

  test('a long card keeps the vertical pan and overscroll contain', async ({ page }) => {
    await open(page);
    await openCard(page);
    const long = await card(page).evaluate((el) => {
      const s = getComputedStyle(el);
      return { touchAction: s.touchAction, overscroll: s.overscrollBehaviorY };
    });
    expect(long).toEqual({ touchAction: 'pan-y', overscroll: 'contain' });
  });

  test('a tap on a plain row does nothing: it does not close the card and does not reach the next row', async ({
    page,
  }) => {
    await open(page, { outline: SMALL });
    await list(page).evaluate((el) => (el.scrollTop = 600));
    await openCard(page);
    const before = await scrollTopOf(list(page));
    for (const text of ['The pyramids', 'Who the workers were', 'Writing and the scribes']) {
      await page.getByText(text, { exact: true }).tap();
      await expect(card(page)).toBeVisible();
    }
    expect(await scrollTopOf(list(page))).toBe(before);
    await expect(page.locator('.outline-flash')).toHaveCount(0);
  });

  test('the wheel at both ends of a long card never moves the conversation', async ({ page, browserName }) => {
    test.skip(browserName !== 'chromium', 'mobile WebKit has no mouse wheel');
    await open(page);
    await list(page).evaluate((el) => (el.scrollTop = 1200));
    const conversation = await scrollTopOf(list(page));
    await openCard(page);
    const p = await rowPoint(page);
    await page.mouse.move(p.x, p.y);
    await page.mouse.wheel(0, -300); // above the top end
    await page.waitForTimeout(200);
    expect(await scrollTopOf(list(page))).toBe(conversation);
    await card(page).evaluate((el) => (el.scrollTop = el.scrollHeight));
    await page.mouse.wheel(0, 300); // below the bottom end
    await page.waitForTimeout(200);
    expect(await scrollTopOf(list(page))).toBe(conversation);
    // Control: the same wheel off the card moves it.
    await page.keyboard.press('Escape');
    await page.mouse.move(100, 400);
    await page.mouse.wheel(0, -300);
    await expect.poll(() => scrollTopOf(list(page))).toBeLessThan(conversation);
  });

  test('keyboard: Tab goes from the tab into the list, Enter jumps, Escape closes', async ({ page }) => {
    await open(page, { outline: SMALL });
    await tabOf(page).focus();
    await page.keyboard.press('Enter');
    await expect(card(page)).toBeVisible();
    await page.keyboard.press('Tab');
    const first = page.getByTestId('outline-jump').first();
    await expect(first).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(page.getByTestId('outline-jump').nth(1)).toBeFocused();
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Enter');
    await expect(card(page)).toHaveCount(0);
    await expect(question(page, 2)).toHaveClass(/outline-flash/);
    expect(await page.evaluate(() => document.activeElement?.textContent)).toContain('Earlier question 2');
    await openCard(page);
    await page.keyboard.press('Escape');
    await expect(card(page)).toHaveCount(0);
  });

  test('a link to a part that the page did not load gives one short line, and nothing moves', async ({
    page,
  }) => {
    await open(page, {
      outline: [{ text: 'Far back', done: true, turn: 'trace-not-on-the-page', sub: [] }],
    });
    await list(page).evaluate((el) => (el.scrollTop = 900));
    await openCard(page);
    await page.getByTestId('outline-jump').tap();
    await expect(page.getByRole('status')).toHaveText('That part of the conversation is not loaded.');
    await expect(card(page)).toBeVisible();
    expect(await scrollTopOf(list(page))).toBe(900);
  });

  test('a jump during a running answer stays where it is, also when the page followed the end', async ({
    page,
    browserName,
  }) => {
    test.skip(browserName !== 'chromium', 'the follow mode is measured in Chromium, as in scroll-follow.spec.ts');
    const { connections } = await open(page);
    await sendChatMessage(page, 'Explain the whole design');
    await expect.poll(() => connections.length).toBeGreaterThan(1);
    const ws = connections[connections.length - 1];
    let seq = 0;
    const push = (n: number) => {
      for (let i = 0; i < n; i++) {
        seq += 1;
        serverSend(ws, { type: 'TEXT_DELTA', seq, session_id: TEST_SESSION, data: { text: FILLER } });
      }
    };
    push(12);
    // The owner goes to the end: from there the page follows the text.
    const toEnd = page.getByRole('button', { name: 'Scroll to the end' });
    await toEnd.tap();
    const end = await scrollTopOf(list(page));
    push(4);
    await expect.poll(() => scrollTopOf(list(page))).toBeGreaterThan(end); // control: it follows
    await openCard(page);
    await jumpRow(page, 8).tap();
    await expect(question(page, 7)).toHaveClass(/outline-flash/);
    const placed = await scrollTopOf(list(page));
    const l = (await list(page).boundingBox())!;
    expect(Math.abs((await question(page, 7).boundingBox())!.y - l.y)).toBeLessThanOrEqual(2);
    push(10);
    await page.waitForTimeout(600);
    expect(await scrollTopOf(list(page))).toBe(placed);
    // The way back to the end works as after a scroll by hand.
    await toEnd.tap();
    await expect.poll(() => scrollTopOf(list(page))).toBeGreaterThan(placed);
  });

  test('reduced motion: the highlight has no animation, and goes away', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await open(page, { outline: SMALL });
    await openCard(page);
    await page.getByTestId('outline-jump').first().tap();
    const flash = question(page, 2);
    await expect(flash).toHaveClass(/outline-flash/);
    expect(await flash.evaluate((el) => getComputedStyle(el).animationName)).toBe('none');
    await expect(flash).not.toHaveClass(/outline-flash/, { timeout: 4000 });
  });

  test('with motion allowed the highlight fades', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'no-preference' });
    await open(page, { outline: SMALL });
    await openCard(page);
    await page.getByTestId('outline-jump').first().tap();
    const flash = question(page, 2);
    expect(await flash.evaluate((el) => getComputedStyle(el).animationName)).toBe('outline-flash');
  });

  test('shots for the report: covered, open and sub items, light and dark', async ({ page, browserName }) => {
    test.skip(browserName !== 'chromium', 'one set of shots is enough');
    const dir = process.env.OUTLINE_SHOTS_DIR;
    test.skip(!dir, 'the shots are made only when OUTLINE_SHOTS_DIR is set');
    const items: Item[] = [
      {
        text: 'The pyramids',
        done: false,
        sub: [
          { text: 'How the blocks were moved', done: true, turn: 'trace-1' },
          { text: 'Who the workers were', done: false },
        ],
      },
      { text: 'Religion', done: true, turn: 'trace-3', sub: [] },
      { text: 'Daily life', done: false, sub: [] },
      {
        text: 'Writing and the scribes',
        done: true,
        turn: 'trace-5',
        sub: [{ text: 'Papyrus', done: true, turn: 'trace-5' }],
      },
      { text: 'Trade on the Nile', done: false, sub: [] },
    ];
    for (const scheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await open(page, { outline: items });
      await list(page).evaluate((el) => (el.scrollTop = 900));
      await openCard(page);
      await page.screenshot({ path: `${dir}/outline-jump-${scheme}.png` });
    }
  });
});
