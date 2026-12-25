/**
 * Playwright e2e tests for the live step surface of a long turn (FRE-1996).
 *
 * A turn with helpers and many rounds used to list every step in the footer, without a height
 * limit. The list pushed the message list to zero height on a phone. Now the footer shows one
 * line (the step that runs now), the count of finished steps, and a control that opens the full
 * list in a box of its own, with at most about one third of the screen height (it takes 13 percent, so
 * that the message list keeps 40 percent with the composer at 6 lines).
 *
 * jsdom has no layout, so the geometry runs in a real browser at the size of a phone. The step
 * names are invented.
 */

import { test, expect, type Page, type WebSocketRoute } from '@playwright/test';
import { TEST_SESSION, sendChatMessage, serverSend, stubRest, stubWebSocket } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const SCREEN_HEIGHT = 844;
const LIST = 'main main';

const HELPER_TASKS = ['Survey of harbor records', 'Tally of lantern prices', 'Map of ferry routes'];

interface Feed {
  ws: WebSocketRoute;
  seq: number;
}

function phaseStart(
  f: Feed,
  phaseId: string,
  phase: string,
  detail: string | null,
  parentId: string | null = null,
): void {
  f.seq += 1;
  serverSend(f.ws, {
    type: 'PHASE_START',
    session_id: TEST_SESSION,
    seq: f.seq,
    data: { phase, phase_id: phaseId, started_at: new Date().toISOString(), detail, parent_id: parentId },
  });
}

function phaseEnd(f: Feed, phaseId: string, phase: string, ok: boolean, parentId: string | null = null): void {
  f.seq += 1;
  serverSend(f.ws, {
    type: 'PHASE_END',
    session_id: TEST_SESSION,
    seq: f.seq,
    data: { phase, phase_id: phaseId, parent_id: parentId, ok },
  });
}

/** Send one message, then run 3 helpers and 27 finished rounds (30 steps in all, 3 still running). */
async function longTurn(page: Page): Promise<Feed> {
  await stubRest(page);
  const { wsReady } = await stubWebSocket(page);
  await page.goto(CHAT_URL);
  await page.waitForSelector('[placeholder="Message Seshat..."]');
  await sendChatMessage(page, 'Compare the harbor records');
  const f: Feed = { ws: await wsReady, seq: 0 };

  phaseStart(f, 'exp', 'expansion', '3 helpers');
  HELPER_TASKS.forEach((task, i) => phaseStart(f, `h${i}`, 'sub_agent', task, 'exp'));
  for (let i = 0; i < 26; i++) {
    phaseStart(f, `r${i}`, 'synthesis', `round ${i + 1}`);
    phaseEnd(f, `r${i}`, 'synthesis', true);
  }
  return f;
}

async function listHeight(page: Page): Promise<number> {
  const box = await page.locator(LIST).first().boundingBox();
  expect(box).not.toBeNull();
  return box!.height;
}

const toggle = (page: Page) => page.getByRole('button', { name: /steps? done/ });

test.describe('A turn with many steps keeps the conversation readable (FRE-1996)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('AC-1: the message list keeps 40 percent of the screen, closed, open, and with a 6 line composer', async ({
    page,
  }) => {
    await longTurn(page);
    await page.waitForTimeout(800); // the 30 steps arrive and render
    const min = SCREEN_HEIGHT * 0.4;

    const closed = await listHeight(page);
    console.log(`AC-1 list height closed: ${closed}px of ${SCREEN_HEIGHT}px`);
    expect(closed).toBeGreaterThanOrEqual(min);
    await expect(toggle(page)).toBeVisible();

    await toggle(page).click();
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'true');
    const open = await listHeight(page);
    console.log(`AC-1 list height open: ${open}px`);
    expect(open).toBeGreaterThanOrEqual(min);

    await page.fill('[placeholder="Message Seshat..."]', Array.from({ length: 6 }, (_, i) => `line ${i + 1}`).join('\n'));
    const openAndTyping = await listHeight(page);
    console.log(`AC-1 list height open, 6 lines in the composer: ${openAndTyping}px`);
    expect(openAndTyping).toBeGreaterThanOrEqual(min);

    await toggle(page).click();
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
    const closedAndTyping = await listHeight(page);
    console.log(`AC-1 list height closed, 6 lines in the composer: ${closedAndTyping}px`);
    expect(closedAndTyping).toBeGreaterThanOrEqual(min);
  });

  test('the footer as a whole stays under 60 percent of the screen, also with tools and thinking', async ({ page }) => {
    const f = await longTurn(page);
    for (let i = 0; i < 8; i++) {
      f.seq += 1;
      serverSend(f.ws, {
        type: 'TOOL_CALL_START',
        session_id: TEST_SESSION,
        seq: f.seq,
        data: { tool_name: `lookup_${i}`, tool_call_id: `t${i}` },
      });
    }
    await toggle(page).click();
    await page.getByRole('button', { name: /Using \d+ tools/ }).click();
    await page.fill('[placeholder="Message Seshat..."]', Array.from({ length: 12 }, (_, i) => `line ${i + 1}`).join('\n'));
    const footer = await page.locator('footer').boundingBox();
    expect(footer).not.toBeNull();
    console.log(`footer height with everything open: ${footer!.height}px of ${SCREEN_HEIGHT}px`);
    expect(footer!.height).toBeLessThanOrEqual(SCREEN_HEIGHT * 0.6 + 2);
    // The header, the footer cap and this much in the footer leave the list a quarter of the screen at least.
    expect(await listHeight(page)).toBeGreaterThanOrEqual(SCREEN_HEIGHT * 0.25);
  });

  test('AC-2: the closed form shows the running step and the count of finished steps; a tap opens and closes', async ({
    page,
  }) => {
    await longTurn(page);
    // Three helpers run at the same time: one line with their number and the time.
    await expect(page.getByTestId('phase-helpers')).toContainText(/3 helpers work/);
    await expect(page.getByTestId('phase-helpers')).toContainText(/\d+s/);
    await expect(toggle(page)).toHaveText(/26 steps done/);
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
    // The closed form shows no row of a finished step.
    await expect(page.getByTestId('phase-r0')).toHaveCount(0);

    await toggle(page).click();
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'true');
    await expect(page.getByTestId('phase-r0')).toBeAttached();
    await expect(page.getByTestId('phase-h1')).toContainText('Tally of lantern prices');

    await toggle(page).click();
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
    await expect(page.getByTestId('phase-r0')).toHaveCount(0);
  });

  test('the open list has its own scroll, at most one third of the screen, and shows the newest step', async ({
    page,
  }) => {
    const f = await longTurn(page);
    await toggle(page).click();
    const region = page.getByTestId('phase-list');
    await expect(region).toBeVisible();
    const box = await region.boundingBox();
    console.log(`open list box height: ${box!.height}px (limit ${(SCREEN_HEIGHT / 3).toFixed(0)}px)`);
    expect(box!.height).toBeLessThanOrEqual(SCREEN_HEIGHT / 3 + 2);
    const own = await region.evaluate((el) => ({ scrollHeight: el.scrollHeight, clientHeight: el.clientHeight, overflowY: getComputedStyle(el).overflowY }));
    expect(own.scrollHeight).toBeGreaterThan(own.clientHeight);
    expect(['auto', 'scroll']).toContain(own.overflowY);
    // The newest step is in view, also after a new step arrives.
    phaseStart(f, 'last', 'synthesis', 'round 99');
    const newest = page.getByTestId('phase-last');
    await expect(newest).toBeVisible();
    await expect
      .poll(async () => {
        const r = await region.boundingBox();
        const n = await newest.boundingBox();
        return n !== null && r !== null && n.y >= r.y - 1 && n.y + n.height <= r.y + r.height + 1;
      })
      .toBe(true);
  });

  test('AC-3: a failed step shows without opening the list', async ({ page }) => {
    const f = await longTurn(page);
    phaseStart(f, 'bad', 'artifact_build', 'Build of the ferry chart');
    phaseEnd(f, 'bad', 'artifact_build', false);
    const failed = page.getByTestId('phase-bad');
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
    await expect(failed).toBeVisible();
    await expect(failed).toHaveAttribute('data-state', 'error');
    await expect(failed).toContainText(/failed/);
  });

  test('"Waiting for your choice" as the running step stays visible', async ({ page }) => {
    await stubRest(page);
    const { wsReady } = await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await page.waitForSelector('[placeholder="Message Seshat..."]');
    await sendChatMessage(page, 'Compare the harbor records');
    const f: Feed = { ws: await wsReady, seq: 0 };
    phaseStart(f, 'a', 'synthesis', 'round 1');
    phaseEnd(f, 'a', 'synthesis', true);
    phaseStart(f, 'w', 'waiting_for_choice', null);
    await expect(page.getByTestId('phase-w')).toContainText('Waiting for your choice');
    await expect(page.getByTestId('phase-w')).toBeVisible();
  });

  test('a long step name uses one line and ends with an ellipsis in the closed form', async ({ page }) => {
    await stubRest(page);
    const { wsReady } = await stubWebSocket(page);
    await page.goto(CHAT_URL);
    await page.waitForSelector('[placeholder="Message Seshat..."]');
    await sendChatMessage(page, 'Compare the harbor records');
    const f: Feed = { ws: await wsReady, seq: 0 };
    phaseStart(
      f,
      'long',
      'sub_agent',
      'Survey of every harbor record, ferry timetable, lantern invoice and tide table of the northern coast since the first charter',
    );
    const row = page.getByTestId('phase-long');
    await expect(row).toBeVisible();
    const m = await row.evaluate((el) => {
      const label = el.querySelector('span.font-mono') as HTMLElement;
      const line = label.parentElement as HTMLElement;
      return {
        textOverflow: getComputedStyle(label).textOverflow,
        truncated: label.scrollWidth > label.clientWidth,
        lineHeight: line.getBoundingClientRect().height,
        rowRight: line.getBoundingClientRect().right,
      };
    });
    expect(m.textOverflow).toBe('ellipsis');
    expect(m.truncated).toBe(true);
    expect(m.lineHeight).toBeLessThan(28);
    expect(m.rowRight).toBeLessThanOrEqual(390);
  });

  test('AC-5: the document does not scroll, with the list open', async ({ page }) => {
    await longTurn(page);
    await toggle(page).click();
    const doc = await page.evaluate(() => ({
      scrollY: window.scrollY,
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
    }));
    expect(doc.scrollY).toBe(0);
    expect(Math.abs(doc.scrollHeight - doc.innerHeight)).toBeLessThanOrEqual(2);
  });
});
