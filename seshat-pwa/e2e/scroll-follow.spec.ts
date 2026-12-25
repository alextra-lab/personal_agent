/**
 * Playwright e2e tests for the scroll behavior of the message list (FRE-1995).
 *
 * While an answer streams, the list must not move, so that the owner can read from the first
 * line. jsdom has no layout, so every acceptance criterion here runs in a real browser at the
 * size of a phone, against a stubbed WebSocket.
 *
 * Behavior under test: a send puts the sent message near the top; text, notes and tool steps
 * do not move the view; a button goes to the end, and from there the view follows the text
 * until the owner scrolls up; a card that needs the owner, and an error, scroll into view.
 */

import { test, expect, type Page, type WebSocketRoute } from '@playwright/test';
import { TEST_SESSION, sendChatMessage, serverSend, stubRest } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const LIST = 'main main';

const CHUNK =
  'This is one piece of a long answer. It holds a few sentences, so that twenty five pieces ' +
  'are taller than the visible list of a phone, and the owner has something to read.\n\n';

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

interface Stream {
  ws: WebSocketRoute;
  seq: number;
}

/**
 * Stub the socket and keep every connection. A restored conversation opens one connection at
 * load (the attach), and the send then opens another, so the test must talk to the newest.
 */
async function stubSockets(page: Page): Promise<WebSocketRoute[]> {
  const connections: WebSocketRoute[] = [];
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (ws) => {
    ws.onMessage(() => undefined);
    connections.push(ws);
  });
  return connections;
}

/** Send a message and return the socket that the send opened. */
async function sendAndConnect(
  page: Page,
  connections: WebSocketRoute[],
  text: string,
  typed = false,
): Promise<Stream> {
  const before = connections.length;
  if (typed) {
    // Real key presses (space, arrows): the owner sends within a moment of the last key.
    await page.locator('[placeholder="Message Seshat..."]').pressSequentially(text);
    await page.click('[aria-label="Send message"]');
  } else {
    await sendChatMessage(page, text);
  }
  await expect.poll(() => connections.length).toBeGreaterThan(before);
  return { ws: connections[connections.length - 1], seq: 0 };
}

/** Open the page, send a message, and return the open socket. */
async function openAndSend(
  page: Page,
  turns: number,
  text = 'Explain the whole design',
  typed = false,
): Promise<Stream> {
  await stubRest(page);
  if (turns > 0) await stubHistory(page, turns);
  const connections = await stubSockets(page);
  await page.goto(CHAT_URL);
  await page.locator(LIST).first().waitFor();
  if (turns > 0) await expect(page.getByText('Earlier question 0').first()).toBeAttached();
  return sendAndConnect(page, connections, text, typed);
}

function pushText(s: Stream, pieces: number): void {
  for (let i = 0; i < pieces; i++) {
    s.seq += 1;
    serverSend(s.ws, { type: 'TEXT_DELTA', seq: s.seq, session_id: TEST_SESSION, data: { text: CHUNK } });
  }
}

function pushFrame(s: Stream, frame: Record<string, unknown>): void {
  s.seq += 1;
  serverSend(s.ws, { seq: s.seq, session_id: TEST_SESSION, ...frame });
}

interface Geometry {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
  /** The distance from the bottom of the content to the bottom of the visible list. */
  gapToEnd: number;
}

async function geometry(page: Page): Promise<Geometry> {
  return page.locator(LIST).first().evaluate((el) => {
    return {
      scrollTop: el.scrollTop,
      scrollHeight: el.scrollHeight,
      clientHeight: el.clientHeight,
      gapToEnd: el.scrollHeight - el.scrollTop - el.clientHeight,
    };
  });
}

/** The top of an element, as a fraction of the visible list (0 = top edge, 1 = bottom edge). */
async function topFraction(page: Page, locator: ReturnType<Page['locator']>): Promise<number> {
  const list = await page.locator(LIST).first().boundingBox();
  const box = await locator.boundingBox();
  expect(list).not.toBeNull();
  expect(box).not.toBeNull();
  return (box!.y - list!.y) / list!.height;
}

const toEndButton = (page: Page) => page.getByRole('button', { name: 'Scroll to the end' });

async function inListView(page: Page, locator: ReturnType<Page['locator']>): Promise<boolean> {
  const list = await page.locator(LIST).first().boundingBox();
  const box = await locator.boundingBox();
  if (list === null || box === null) return false;
  return box.y >= list.y - 1 && box.y + box.height <= list.y + list.height + 1;
}

test.describe('The page stays still while an answer streams (FRE-1995)', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('AC-1: 25 pieces of text do not change the scroll position of the list', async ({ page }) => {
    const s = await openAndSend(page, 10);
    await expect(page.getByText('Explain the whole design')).toBeVisible();
    // Let the scroll after the send settle, then measure.
    await page.waitForTimeout(500);
    const before = await geometry(page);

    for (let round = 0; round < 5; round++) {
      pushText(s, 5);
      await page.waitForTimeout(100);
    }
    await expect(page.getByText('This is one piece of a long answer.').last()).toBeAttached();
    await page.waitForTimeout(700);
    const after = await geometry(page);

    // The answer is real: it is taller than the visible list.
    expect(after.scrollHeight - before.scrollHeight).toBeGreaterThan(0);
    expect(after.scrollTop).toBe(before.scrollTop);
    console.log(`AC-1 scrollTop before=${before.scrollTop} after=${after.scrollTop} scrollHeight ${before.scrollHeight} -> ${after.scrollHeight}`);
  });

  test('AC-1: a message typed with the keyboard, sent at once, still leaves the list still', async ({ page }) => {
    // Key presses of the composer (a space, an arrow key) are not scrolling of the list. If they
    // were read as the owner's scrolling, the scroll of the send would switch on following.
    const s = await openAndSend(page, 10, 'Explain the whole design', true);
    await page.waitForTimeout(500);
    const before = await geometry(page);
    for (let round = 0; round < 5; round++) {
      pushText(s, 5);
      await page.waitForTimeout(100);
    }
    await page.waitForTimeout(700);
    const after = await geometry(page);
    expect(after.scrollHeight - before.scrollHeight).toBeGreaterThan(1000);
    expect(after.scrollTop).toBe(before.scrollTop);
    console.log(`AC-1 typed send: scrollTop ${before.scrollTop} -> ${after.scrollTop}`);
  });

  test('AC-1: tool steps and phases do not change the scroll position either', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 3);
    await page.waitForTimeout(600);
    const before = await geometry(page);

    for (let i = 0; i < 6; i++) {
      pushFrame(s, {
        type: 'TOOL_CALL_START',
        data: { tool_name: `search_${i}`, tool_call_id: `c${i}` },
      });
      pushFrame(s, {
        type: 'TOOL_CALL_END',
        data: { tool_name: `search_${i}`, tool_call_id: `c${i}`, result: '' },
      });
      pushText(s, 4);
      await page.waitForTimeout(100);
    }
    await page.waitForTimeout(700);
    const after = await geometry(page);
    // The text and the tool steps arrived: the content is taller, and the view did not move.
    expect(after.scrollHeight - before.scrollHeight).toBeGreaterThan(1000);
    expect(after.scrollTop).toBe(before.scrollTop);
    console.log(`AC-1 tools scrollTop ${before.scrollTop} -> ${after.scrollTop}, scrollHeight ${before.scrollHeight} -> ${after.scrollHeight}`);
  });

  test('AC-2: the sent message stands in the upper part of the list, in a long conversation', async ({ page }) => {
    await openAndSend(page, 10, 'A question in a long conversation');
    const sent = page.getByText('A question in a long conversation');
    await expect(sent).toBeVisible();
    await page.waitForTimeout(500);
    const fraction = await topFraction(page, sent);
    console.log(`AC-2 long conversation: top of the sent message at ${(fraction * 100).toFixed(1)} percent of the list`);
    expect(fraction).toBeGreaterThanOrEqual(0);
    expect(fraction).toBeLessThan(0.25);
  });

  test('AC-2: the sent message is in the upper part in a new conversation with one message', async ({ page }) => {
    const s = await openAndSend(page, 0, 'The first message of a new conversation');
    const sent = page.getByText('The first message of a new conversation');
    await expect(sent).toBeVisible();
    pushText(s, 1);
    await page.waitForTimeout(500);
    const fraction = await topFraction(page, sent);
    console.log(`AC-2 new conversation: top of the sent message at ${(fraction * 100).toFixed(1)} percent of the list`);
    expect(fraction).toBeGreaterThanOrEqual(0);
    expect(fraction).toBeLessThan(0.25);
  });

  test('AC-2: a short conversation gets space below the message, so that it reaches the top', async ({ page }) => {
    // One earlier turn is shorter than the list. Without space below, the message cannot reach the top.
    const s = await openAndSend(page, 1, 'A question after a short history');
    const sent = page.getByText('A question after a short history');
    pushText(s, 1);
    await page.waitForTimeout(500);
    const fraction = await topFraction(page, sent);
    console.log(`AC-2 short conversation: top of the sent message at ${(fraction * 100).toFixed(1)} percent of the list`);
    expect(fraction).toBeLessThan(0.25);
  });

  test('AC-2: the keyboard that closes after the send does not move the message off the top', async ({ page }) => {
    // The on-screen keyboard shows while the owner types, and closes after the send. The list
    // changes its height. The sent message must stay at the top.
    await stubRest(page);
    await stubHistory(page, 10);
    const connections = await stubSockets(page);
    await page.goto(CHAT_URL);
    await page.locator(LIST).first().waitFor();
    await expect(page.getByText('Earlier question 0').first()).toBeAttached();
    await page.setViewportSize({ width: 390, height: 520 }); // keyboard open
    const s = await sendAndConnect(page, connections, 'Sent while the keyboard shows');
    await page.setViewportSize({ width: 390, height: 844 }); // keyboard closed
    await page.waitForTimeout(300);
    pushText(s, 10);
    await page.waitForTimeout(500);
    const fraction = await topFraction(page, page.getByText('Sent while the keyboard shows'));
    console.log(`AC-2 keyboard closed: top of the sent message at ${(fraction * 100).toFixed(1)} percent of the list`);
    expect(fraction).toBeGreaterThanOrEqual(0);
    expect(fraction).toBeLessThan(0.25);
  });

  test('AC-3: the button shows, goes to the end, the view follows, and scrolling up stops it', async ({ page }) => {
    const s = await openAndSend(page, 10);
    await expect(toEndButton(page)).toHaveCount(0);

    pushText(s, 20);
    // The end is out of the view now: the button shows.
    await expect(toEndButton(page)).toBeVisible();
    await page.waitForTimeout(300);
    const reading = await geometry(page);

    // The button goes to the end (a smooth scroll, so poll).
    await toEndButton(page).click();
    await expect.poll(async () => (await geometry(page)).gapToEnd, { timeout: 5000 }).toBeLessThanOrEqual(2);
    await expect(toEndButton(page)).toHaveCount(0);
    const atEnd = await geometry(page);
    expect(atEnd.scrollTop).toBeGreaterThan(reading.scrollTop);

    // At the end, the view follows new text.
    pushText(s, 6);
    await page.waitForTimeout(500);
    const followed = await geometry(page);
    expect(followed.scrollHeight).toBeGreaterThan(atEnd.scrollHeight);
    expect(followed.gapToEnd).toBeLessThanOrEqual(2);
    expect(followed.scrollTop).toBeGreaterThan(atEnd.scrollTop);

    // The owner scrolls up with the wheel: following stops, the button shows.
    const box = await page.locator(LIST).first().boundingBox();
    await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
    await page.mouse.wheel(0, -700);
    await page.waitForTimeout(300);
    const up = await geometry(page);
    expect(up.scrollTop).toBeLessThan(followed.scrollTop);
    pushText(s, 6);
    await page.waitForTimeout(500);
    const still = await geometry(page);
    expect(still.scrollTop).toBe(up.scrollTop);
    await expect(toEndButton(page)).toBeVisible();
    console.log(
      `AC-3 reading=${reading.scrollTop} atEnd=${atEnd.scrollTop} followed=${followed.scrollTop} up=${up.scrollTop} still=${still.scrollTop}`,
    );
  });

  test('AC-3: the owner scrolls to the end by hand, and the view follows again', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await expect(toEndButton(page)).toBeVisible();
    const box = await page.locator(LIST).first().boundingBox();
    await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
    await page.mouse.wheel(0, 20000);
    await expect.poll(async () => (await geometry(page)).gapToEnd, { timeout: 5000 }).toBeLessThanOrEqual(2);
    const atEnd = await geometry(page);
    pushText(s, 4);
    await page.waitForTimeout(500);
    const followed = await geometry(page);
    expect(followed.scrollTop).toBeGreaterThan(atEnd.scrollTop);
    expect(followed.gapToEnd).toBeLessThanOrEqual(2);
  });

  test('AC-4: a question card that arrives while the owner reads is in view', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await page.waitForTimeout(400);
    const reading = await geometry(page);
    expect(reading.gapToEnd).toBeGreaterThan(200); // the card would be below the view

    pushFrame(s, {
      type: 'tool_approval_request',
      trace_id: 'trace-q',
      request_id: '33333333-4444-4555-8666-777777777777',
      tool: 'ask_owner',
      args: {
        questions: [
          {
            text: 'When do you travel?',
            choices: [{ label: 'January' }, { label: 'February' }],
            multi_select: false,
          },
        ],
      },
      risk_level: 'high',
      reason: 'Seshat has 1 question for you.',
      expires_at: new Date(Date.now() + 120_000).toISOString(),
      worker: null,
      session_option: false,
    });
    const card = page.getByText('When do you travel?');
    await expect(card).toBeVisible();
    await expect.poll(() => inListView(page, card), { timeout: 5000 }).toBe(true);
    await expect.poll(() => inListView(page, page.getByRole('button', { name: /February/ })), { timeout: 5000 }).toBe(true);
  });

  test('AC-4: an approval card that arrives while the owner reads is in view', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await page.waitForTimeout(400);
    expect((await geometry(page)).gapToEnd).toBeGreaterThan(200);

    pushFrame(s, {
      type: 'INTERRUPT',
      data: { context: 'Delete the old branch?', options: ['Yes', 'No'] },
    });
    const card = page.getByText('Delete the old branch?');
    await expect(card).toBeVisible();
    await expect.poll(() => inListView(page, card), { timeout: 5000 }).toBe(true);
    await expect.poll(() => inListView(page, page.getByRole('button', { name: 'No', exact: true })), { timeout: 5000 }).toBe(true);
  });

  test('AC-4: an error that arrives while the owner reads is in view', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await page.waitForTimeout(400);
    expect((await geometry(page)).gapToEnd).toBeGreaterThan(200);

    pushFrame(s, {
      type: 'RUN_ERROR',
      trace_id: 'trace-err',
      data: {
        category: 'model_server',
        reason: 'The local model server returned HTTP 500.',
        next_step: 'Check that the model server is running.',
        actions: ['retry', 'stop'],
        partial: false,
      },
    });
    const card = page.getByRole('alert').filter({ hasText: 'Model server error' });
    await expect(card).toBeVisible();
    await expect.poll(() => inListView(page, card), { timeout: 5000 }).toBe(true);
  });

  test('the footer grows with steps, and the sent message stays at the top, with the list of steps closed and open', async ({ page }) => {
    const s = await openAndSend(page, 10, 'A question with a long turn');
    const sent = page.getByText('A question with a long turn');
    pushText(s, 6);
    for (let i = 0; i < 12; i++) {
      pushFrame(s, {
        type: 'PHASE_START',
        data: { phase: 'synthesis', phase_id: `r${i}`, started_at: new Date().toISOString(), detail: `round ${i + 1}`, parent_id: null },
      });
      pushFrame(s, { type: 'PHASE_END', data: { phase: 'synthesis', phase_id: `r${i}`, parent_id: null, ok: true } });
    }
    pushFrame(s, {
      type: 'PHASE_START',
      data: { phase: 'synthesis', phase_id: 'now', started_at: new Date().toISOString(), detail: 'round 13', parent_id: null },
    });
    const toggle = page.getByRole('button', { name: /steps? done/ });
    await expect(toggle).toBeVisible();
    await page.waitForTimeout(400);
    const closed = await topFraction(page, sent);
    await toggle.click();
    await page.waitForTimeout(400);
    const open = await topFraction(page, sent);
    await toggle.click();
    await page.waitForTimeout(400);
    const closedAgain = await topFraction(page, sent);
    console.log(`steps list: sent message top at closed=${(closed * 100).toFixed(1)} open=${(open * 100).toFixed(1)} closed again=${(closedAgain * 100).toFixed(1)} percent`);
    for (const f of [closed, open, closedAgain]) {
      expect(f).toBeGreaterThanOrEqual(0);
      expect(f).toBeLessThan(0.25);
    }
  });

  test('at the end, the view stays at the end when the list of steps opens and closes', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await expect(toEndButton(page)).toBeVisible();
    await toEndButton(page).click();
    await expect.poll(async () => (await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
    for (let i = 0; i < 6; i++) {
      pushFrame(s, {
        type: 'PHASE_START',
        data: { phase: 'synthesis', phase_id: `r${i}`, started_at: new Date().toISOString(), detail: `round ${i + 1}`, parent_id: null },
      });
      pushFrame(s, { type: 'PHASE_END', data: { phase: 'synthesis', phase_id: `r${i}`, parent_id: null, ok: true } });
    }
    const toggle = page.getByRole('button', { name: /steps? done/ });
    await expect(toggle).toBeVisible();
    await page.waitForTimeout(300);
    expect((await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
    await toggle.click();
    await page.waitForTimeout(300);
    expect((await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
    await toggle.click();
    await page.waitForTimeout(300);
    expect((await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
  });

  test.describe('after a card that the owner answered (FRE-1995, follow-up)', () => {
    const QUESTION = {
      type: 'tool_approval_request',
      trace_id: 'trace-q',
      request_id: '33333333-4444-4555-8666-777777777777',
      tool: 'ask_owner',
      args: {
        questions: [
          { text: 'When do you travel?', choices: [{ label: 'January' }, { label: 'February' }], multi_select: false },
        ],
      },
      risk_level: 'high',
      reason: 'Seshat has 1 question for you.',
      worker: null,
      session_option: false,
    };

    async function answerQuestion(page: Page): Promise<void> {
      await page.getByRole('button', { name: /February/ }).click();
      await page.getByRole('button', { name: 'Send', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Send', exact: true })).toHaveCount(0);
    }

    async function answerInterrupt(page: Page): Promise<void> {
      await page.getByRole('button', { name: 'No', exact: true }).click();
      await expect(page.getByText('Delete the old branch?')).toHaveCount(0);
    }

    const cards: [string, (s: Stream) => void, (page: Page) => Promise<void>][] = [
      [
        'question card',
        (s) => pushFrame(s, { ...QUESTION, expires_at: new Date(Date.now() + 300_000).toISOString() }),
        answerQuestion,
      ],
      [
        'approval card',
        (s) => pushFrame(s, { type: 'INTERRUPT', data: { context: 'Delete the old branch?', options: ['Yes', 'No'] } }),
        answerInterrupt,
      ],
    ];

    for (const [name, arrive, answer] of cards) {
      test(`a ${name} in view, then answered: 25 pieces of text do not move the list`, async ({ page }) => {
        const s = await openAndSend(page, 10);
        pushText(s, 20); // the owner reads from the first line
        await page.waitForTimeout(300);
        arrive(s);
        await expect.poll(async () => (await geometry(page)).gapToEnd).toBeLessThanOrEqual(2); // the card is in view
        await answer(page);
        await page.waitForTimeout(300);
        const before = await geometry(page);

        for (let round = 0; round < 5; round++) {
          pushText(s, 5);
          await page.waitForTimeout(100);
        }
        await page.waitForTimeout(700);
        const after = await geometry(page);
        expect(after.scrollHeight - before.scrollHeight).toBeGreaterThan(1000);
        expect(after.scrollTop).toBe(before.scrollTop);
        await expect(toEndButton(page)).toBeVisible();
        console.log(`after a ${name}: scrollTop ${before.scrollTop} -> ${after.scrollTop}`);
      });
    }

    test('at the end before the card, the view follows the text after the card', async ({ page }) => {
      const s = await openAndSend(page, 10);
      pushText(s, 20);
      await expect(toEndButton(page)).toBeVisible();
      await toEndButton(page).click();
      await expect.poll(async () => (await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
      pushFrame(s, { ...QUESTION, expires_at: new Date(Date.now() + 300_000).toISOString() });
      await expect(page.getByText('When do you travel?')).toBeVisible();
      await answerQuestion(page);
      const before = await geometry(page);
      pushText(s, 6);
      await page.waitForTimeout(500);
      const after = await geometry(page);
      expect(after.scrollTop).toBeGreaterThan(before.scrollTop);
      expect(after.gapToEnd).toBeLessThanOrEqual(2);
    });

    test('a second card keeps the first mode: after both, the list stays still', async ({ page }) => {
      const s = await openAndSend(page, 10);
      pushText(s, 20);
      await page.waitForTimeout(300);
      pushFrame(s, { type: 'INTERRUPT', data: { context: 'Delete the old branch?', options: ['Yes', 'No'] } });
      await expect(page.getByText('Delete the old branch?')).toBeVisible();
      await answerInterrupt(page);
      pushFrame(s, { ...QUESTION, expires_at: new Date(Date.now() + 300_000).toISOString() });
      await expect(page.getByText('When do you travel?')).toBeVisible();
      await answerQuestion(page);
      await page.waitForTimeout(300);
      const before = await geometry(page);
      pushText(s, 15);
      await page.waitForTimeout(600);
      expect((await geometry(page)).scrollTop).toBe(before.scrollTop);
    });
  });

  test('a scroll up of more than one screen that the owner did not make (status bar tap) stops following', async ({
    page,
  }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await expect(toEndButton(page)).toBeVisible();
    await toEndButton(page).click();
    await expect.poll(async () => (await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
    // The click of the button counts as an input of the owner for 2 s. Wait, then tap the status bar:
    // it scrolls the list to the top, with no touch on the list.
    await page.waitForTimeout(2500);
    await page.locator(LIST).first().evaluate((el) => {
      el.scrollTop = 0;
    });
    await page.waitForTimeout(300);
    pushText(s, 10);
    await page.waitForTimeout(600);
    expect((await geometry(page)).scrollTop).toBe(0);
    await expect(toEndButton(page)).toBeVisible();
  });

  test('a dev job card scrolls into view when it arrives, not on each change of its step', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 20);
    await page.waitForTimeout(300);
    const card = (state: string, step: string | null, ended = false) => ({
      type: 'STATE_DELTA',
      data: {
        key: 'dev_job',
        value: {
          event: 'state', job_id: 'job-1', mode: 'build', state, ended, step, spend_usd: null, cap_usd: null,
          failure_reason: null, check_result: null, repo_url: null, result_artifact_id: null, main_moved: null,
        },
      },
    });
    pushFrame(s, card('running', null));
    await expect.poll(async () => (await geometry(page)).gapToEnd).toBeLessThanOrEqual(2); // arrives in view
    // The owner reads on: scrolls up. Then the job changes its state while it runs.
    const box = await page.locator(LIST).first().boundingBox();
    await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
    await page.mouse.wheel(0, -900);
    await page.waitForTimeout(300);
    const before = await geometry(page);
    pushFrame(s, card('checking', 'step one'));
    pushFrame(s, card('delivering', 'step two'));
    await page.waitForTimeout(500);
    expect((await geometry(page)).scrollTop).toBe(before.scrollTop);
    // The end of the job is final: it scrolls once into view.
    pushFrame(s, card('succeeded', null, true));
    await expect.poll(async () => (await geometry(page)).gapToEnd).toBeLessThanOrEqual(2);
  });

  test('AC-5: a restored conversation shows its end, and the document does not move', async ({ page }) => {
    await stubRest(page);
    await stubHistory(page, 12);
    await stubSockets(page);
    await page.goto(CHAT_URL);
    await page.locator(LIST).first().waitFor();
    await expect(page.getByText('Earlier question 11').last()).toBeVisible();
    await expect.poll(async () => (await geometry(page)).gapToEnd, { timeout: 5000 }).toBeLessThanOrEqual(2);
    const g = await geometry(page);
    expect(g.scrollTop).toBeGreaterThan(0);
    const doc = await page.evaluate(() => ({
      scrollY: window.scrollY,
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
    }));
    expect(doc.scrollY).toBe(0);
    expect(Math.abs(doc.scrollHeight - doc.innerHeight)).toBeLessThanOrEqual(2);
  });

  test('the document does not move during a send and a long answer', async ({ page }) => {
    const s = await openAndSend(page, 10);
    pushText(s, 25);
    await page.waitForTimeout(500);
    await toEndButton(page).click();
    await page.waitForTimeout(800);
    const doc = await page.evaluate(() => ({
      scrollY: window.scrollY,
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
    }));
    expect(doc.scrollY).toBe(0);
    expect(Math.abs(doc.scrollHeight - doc.innerHeight)).toBeLessThanOrEqual(2);
  });
});
