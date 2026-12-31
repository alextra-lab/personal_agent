/**
 * Playwright e2e tests for the growth of the composer (FRE-2034, repair 2).
 *
 * The owner: when the screen is full and the draft has more than one row, the list above the
 * input box flickers at each typed character. The composer measured its own height by setting
 * `height = 'auto'`, reading `scrollHeight`, and setting the height again. For a moment the box
 * had one row, the list above got taller, and the browser clamped `scrollTop`.
 *
 * jsdom has no layout, so this runs in a real browser at the size of a phone. WebKit runs with
 * E2E_WEBKIT=1 (the owner uses an iPhone). CI installs Chromium only.
 */

import { test, expect, type Page, type WebSocketRoute } from '@playwright/test';
import { TEST_SESSION, serverSend, stubRest } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const LIST = 'main main';
const INPUT = '[data-testid="composer-container"] textarea';

const CHUNK =
  'This is one piece of a long answer. It holds a few sentences, so that the conversation is ' +
  'taller than the visible list of a phone, and the owner has something to read.\n\n';

async function stubHistory(page: Page, turns: number): Promise<void> {
  const now = new Date().toISOString();
  const messages: { role: string; content: string; timestamp: string; trace_id?: string }[] = [];
  for (let i = 0; i < turns; i++) {
    messages.push({ role: 'user', content: `Earlier question ${i}`, timestamp: now });
    messages.push({ role: 'assistant', content: CHUNK.repeat(3), timestamp: now, trace_id: `trace-${i}` });
  }
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
    route.fulfill({ json: messages }),
  );
}

async function openFullList(page: Page): Promise<WebSocketRoute[]> {
  await stubRest(page);
  await stubHistory(page, 10);
  const connections: WebSocketRoute[] = [];
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (ws) => {
    ws.onMessage(() => undefined);
    connections.push(ws);
  });
  await page.goto(CHAT_URL);
  await page.locator(LIST).first().waitFor();
  await expect(page.getByText('Earlier question 0').first()).toBeAttached();
  await page.waitForTimeout(500);
  return connections;
}

interface Reading {
  scrollTop: number;
  clientHeight: number;
  scrollHeight: number;
  inputHeight: number;
}

async function read(page: Page): Promise<Reading> {
  return page.evaluate(
    ([list, input]) => {
      const l = document.querySelector(list) as HTMLElement;
      const i = document.querySelector(input) as HTMLElement;
      return {
        scrollTop: l.scrollTop,
        clientHeight: l.clientHeight,
        scrollHeight: l.scrollHeight,
        inputHeight: i.getBoundingClientRect().height,
      };
    },
    [LIST, INPUT],
  );
}

/** Count the scroll events of the list and the changes of its height from now on. */
async function watch(page: Page): Promise<void> {
  await page.evaluate(
    ([list]) => {
      const l = document.querySelector(list) as HTMLElement;
      const w = window as unknown as { __scrolls: number; __heights: Set<number> };
      w.__scrolls = 0;
      w.__heights = new Set([l.clientHeight]);
      l.addEventListener('scroll', () => {
        w.__scrolls += 1;
      });
      new ResizeObserver(() => w.__heights.add(l.clientHeight)).observe(l);
    },
    [LIST],
  );
}

async function watched(page: Page): Promise<{ scrolls: number; heights: number[] }> {
  return page.evaluate(() => {
    const w = window as unknown as { __scrolls: number; __heights: Set<number> };
    return { scrolls: w.__scrolls, heights: [...w.__heights] };
  });
}

const THREE_ROWS = 'first row of the draft\nsecond row of the draft\nthird row of the draft';

test.describe('The composer grows without moving the list (FRE-2034)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  for (const mode of ['follow', 'free', 'pinned'] as const) {
    test(`criterion 6: a character that adds no row moves nothing, in the mode ${mode}`, async ({
      page,
    }) => {
      const connections = await openFullList(page);

      if (mode === 'free') {
        // The owner scrolls up: the mode becomes 'free'. A wheel event is the owner's input (mobile
        // WebKit has no mouse wheel in the test API), and the scroll that follows it is read as theirs.
        await page.evaluate((list) => {
          const l = document.querySelector(list) as HTMLElement;
          l.dispatchEvent(new WheelEvent('wheel', { deltaY: -400, bubbles: true }));
          l.scrollTop -= 400;
        }, LIST);
        await page.waitForTimeout(400);
      }
      if (mode === 'pinned') {
        // The owner sends a message: it goes to the top, and the answer grows below it.
        await page.fill(INPUT, 'A question that pins');
        await page.click('[aria-label="Send message"]');
        await expect.poll(() => connections.length).toBeGreaterThan(1);
        const ws = connections[connections.length - 1];
        for (let i = 1; i <= 25; i++) {
          serverSend(ws, { type: 'TEXT_DELTA', seq: i, session_id: TEST_SESSION, data: { text: CHUNK } });
        }
        await page.waitForTimeout(600);
      }

      // The draft has three rows. The list is full.
      await page.fill(INPUT, THREE_ROWS);
      await page.waitForTimeout(400);
      await page.focus(INPUT);
      await page.keyboard.press('Control+End');
      const before = await read(page);
      expect(before.scrollHeight).toBeGreaterThan(before.clientHeight * 2);
      await watch(page);

      await page.keyboard.type('x');
      await page.waitForTimeout(400);

      const after = await read(page);
      const seen = await watched(page);
      console.log(
        `mode ${mode}: scrollTop ${before.scrollTop} -> ${after.scrollTop}, list ${before.clientHeight} -> ${after.clientHeight}, scroll events ${seen.scrolls}, list heights ${seen.heights.join(',')}`,
      );
      expect(after.inputHeight).toBe(before.inputHeight);
      expect(after.clientHeight).toBe(before.clientHeight);
      expect(after.scrollTop).toBe(before.scrollTop);
      expect(seen.scrolls).toBe(0);
      expect(seen.heights).toEqual([before.clientHeight]);
    });
  }

  test('criterion 7: the box grows to 200 px, and shrinks when text is deleted', async ({ page }) => {
    await openFullList(page);
    await page.focus(INPUT);

    const one = await read(page);
    await page.fill(INPUT, THREE_ROWS);
    await page.waitForTimeout(200);
    const three = await read(page);
    expect(three.inputHeight).toBeGreaterThan(one.inputHeight);
    expect(three.inputHeight).toBeLessThan(200);

    await page.fill(INPUT, Array.from({ length: 30 }, (_, i) => `row ${i}`).join('\n'));
    await page.waitForTimeout(200);
    expect((await read(page)).inputHeight).toBe(200);

    await page.fill(INPUT, THREE_ROWS);
    await page.waitForTimeout(200);
    expect((await read(page)).inputHeight).toBe(three.inputHeight);

    await page.fill(INPUT, 'one row');
    await page.waitForTimeout(200);
    expect((await read(page)).inputHeight).toBe(one.inputHeight);
  });

  test('a paste of three rows grows the box once and leaves the list in place', async ({ page }) => {
    await openFullList(page);
    await page.focus(INPUT);
    const before = await read(page);
    await watch(page);

    await page.evaluate((text) => {
      const el = document.querySelector('[data-testid="composer-container"] textarea') as HTMLTextAreaElement;
      const data = new DataTransfer();
      data.setData('text/plain', text);
      el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
    }, THREE_ROWS);
    await page.waitForTimeout(400);

    const after = await read(page);
    expect(after.inputHeight).toBeGreaterThan(before.inputHeight);
    expect(after.inputHeight).toBeLessThan(200);
    // The box grew by the rows of the paste, so the list is shorter by that amount and stays at the end.
    const seen = await watched(page);
    expect(seen.heights.length).toBe(2);
  });
});
