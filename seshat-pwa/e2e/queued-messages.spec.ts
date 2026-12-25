/**
 * Playwright e2e tests for the queue of messages sent while a turn runs (FRE-1997, stage 1).
 *
 * Real browser at the size of a phone, a stubbed WebSocket and a stubbed queue API. The stub of the
 * API keeps the list like the server does, so the page shows what the server would show.
 *
 * Behavior under test: Send stands beside Stop while a turn runs; a waiting message shows below
 * the running answer with edit and delete, and does not move the page; after Stop the messages
 * are drafts with a button; when the server starts the queued turn the message goes to the top
 * only when the owner is at the end; a reload shows the waiting messages; a send that the server
 * refuses because a turn runs goes to the queue.
 */

import { test, expect, type Page, type Route, type WebSocketRoute } from '@playwright/test';
import { TEST_SESSION, serverSend, stubRest } from './helpers';

const CHAT_URL = `/c/${TEST_SESSION}`;
const BACKEND = 'http://localhost:9000';
const LIST = 'main main';
const CORS = { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*' };

const CHUNK =
  'This is one piece of a long answer. It holds a few sentences, so that twenty five pieces ' +
  'are taller than the visible list of a phone, and the owner has something to read.\n\n';

interface Item {
  id: string;
  client_msg_id: string;
  text: string;
  attachments: unknown[];
  state: 'waiting' | 'draft';
  created_at: string;
}

/** The stand-in of the queue API: it keeps the list like the server and records the calls. */
class QueueStub {
  items: Item[] = [];
  calls: string[] = [];
  enabled = true;
  turnOpen = true;
  /** When set, the next POST answers this refusal. */
  refuse: string | null = null;
  /** When set, every POST answers this status with no body, after `delayMs`. */
  failStatus: number | null = null;
  delayMs = 0;
  /** The bodies of the POSTs that queued a message. */
  bodies: Array<Record<string, unknown>> = [];
  private n = 0;

  async handle(route: Route): Promise<void> {
    const req = route.request();
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: CORS });
    const path = new URL(req.url()).pathname.split('queued-messages')[1];
    this.calls.push(`${req.method()} ${path}`);
    const json = (body: object, status = 200) => route.fulfill({ status, headers: CORS, json: body });
    if (req.method() === 'GET') {
      return json({ enabled: this.enabled, turn_open: this.turnOpen, items: this.items });
    }
    if (req.method() === 'POST' && path === '') {
      if (this.delayMs > 0) await new Promise((r) => setTimeout(r, this.delayMs));
      if (this.failStatus !== null) return route.fulfill({ status: this.failStatus, headers: CORS, body: 'error' });
      this.bodies.push(req.postDataJSON() as Record<string, unknown>);
      if (this.refuse !== null) return json({ detail: this.refuse }, 409);
      const body = req.postDataJSON() as { client_msg_id: string; text: string; attachments: unknown[] };
      let item = this.items.find((i) => i.client_msg_id === body.client_msg_id);
      if (!item) {
        item = {
          id: `m${++this.n}`,
          client_msg_id: body.client_msg_id,
          text: body.text,
          attachments: body.attachments,
          state: 'waiting',
          created_at: new Date().toISOString(),
        };
        this.items.push(item);
      }
      return json({ item, items: this.items });
    }
    if (req.method() === 'POST' && path === '/send') {
      this.items = this.items.map((i) => ({ ...i, state: 'waiting' as const }));
      return json({ items: this.items, started: !this.turnOpen });
    }
    const id = path.slice(1);
    if (req.method() === 'PATCH') {
      const text = (req.postDataJSON() as { text: string }).text;
      this.items = this.items.map((i) => (i.id === id ? { ...i, text } : i));
      return json({ item: this.items.find((i) => i.id === id), items: this.items });
    }
    if (req.method() === 'DELETE') {
      this.items = this.items.filter((i) => i.id !== id);
      return json({ items: this.items });
    }
    return route.fulfill({ status: 404, headers: CORS });
  }
}

async function stubQueue(page: Page, stub: QueueStub): Promise<void> {
  await page.route((url) => url.pathname.startsWith(`/api/sessions/${TEST_SESSION}/queued-messages`), (r) => stub.handle(r));
}

async function stubHistory(page: Page, turns: number): Promise<void> {
  const now = new Date().toISOString();
  const messages: { role: string; content: string; timestamp: string; trace_id?: string }[] = [];
  for (let i = 0; i < turns; i++) {
    messages.push({ role: 'user', content: `Earlier question ${i}`, timestamp: now });
    messages.push({ role: 'assistant', content: CHUNK.repeat(3), timestamp: now, trace_id: `trace-${i}` });
  }
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) => route.fulfill({ json: messages }));
}

interface Stream {
  ws: WebSocketRoute;
  seq: number;
  connections: WebSocketRoute[];
}

async function stubSockets(page: Page): Promise<WebSocketRoute[]> {
  const connections: WebSocketRoute[] = [];
  await page.routeWebSocket(`ws://localhost:9000/ws/${TEST_SESSION}`, (ws) => {
    ws.onMessage(() => undefined);
    connections.push(ws);
  });
  return connections;
}

async function openAndSend(page: Page, stub: QueueStub, turns = 10, text = 'Explain the whole design'): Promise<Stream> {
  await stubRest(page);
  await stubQueue(page, stub);
  if (turns > 0) await stubHistory(page, turns);
  const connections = await stubSockets(page);
  await page.goto(CHAT_URL);
  await page.locator(LIST).first().waitFor();
  if (turns > 0) await expect(page.getByText('Earlier question 0').first()).toBeAttached();
  const before = connections.length;
  await page.fill('[placeholder="Message Seshat..."]', text);
  await page.click('[aria-label="Send message"]');
  await expect.poll(() => connections.length).toBeGreaterThan(before);
  return { ws: connections[connections.length - 1], seq: 0, connections };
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

/** DONE has no sequence number, so it must not use one: a hole in the numbers stalls the client. */
function pushDone(s: Stream): void {
  serverSend(s.ws, { type: 'DONE', seq: null, session_id: TEST_SESSION });
}

function pushState(s: Stream, key: string, value: unknown): void {
  pushFrame(s, { type: 'STATE_DELTA', data: { key, value } });
}

async function scrollTop(page: Page): Promise<number> {
  return page.locator(LIST).first().evaluate((el) => el.scrollTop);
}

async function topFraction(page: Page, text: string): Promise<number> {
  const list = await page.locator(LIST).first().boundingBox();
  const box = await page.getByText(text).last().boundingBox();
  expect(list).not.toBeNull();
  expect(box).not.toBeNull();
  return (box!.y - list!.y) / list!.height;
}

const queueSend = (page: Page) => page.getByRole('button', { name: 'Queue message' });

async function queueMessage(page: Page, text: string): Promise<void> {
  await page.fill('[placeholder="Message Seshat..."]', text);
  await queueSend(page).click();
  await expect(page.getByTestId('queued-message').filter({ hasText: text })).toBeVisible();
}

test.describe('Messages sent while a turn runs (FRE-1997)', () => {
  test.use({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });

  test('Send stands beside Stop, and a sent message waits below the answer without moving the page', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    await expect(page.getByRole('button', { name: 'Stop generating' })).toBeVisible();
    await expect(queueSend(page)).toBeVisible();
    pushText(s, 8);
    await page.waitForTimeout(600);
    const before = await scrollTop(page);

    await queueMessage(page, 'One more thing to check');
    await page.waitForTimeout(500);

    expect(await scrollTop(page)).toBe(before); // pinned mode: the page does not move
    const card = page.getByTestId('queued-message');
    await expect(card).toContainText('Waits for the answer to end');
    await expect(card.getByRole('button', { name: 'Edit message' })).toBeVisible();
    await expect(card.getByRole('button', { name: 'Delete message' })).toBeVisible();
    // The message waits on the server. It is not in the transcript as a sent message.
    expect(stub.calls).toContain('POST ');
    await expect(page.getByText('One more thing to check')).toHaveCount(1);
  });

  test('the page stays still also when the owner has scrolled up (free mode)', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 8);
    await page.waitForTimeout(500);
    const list = page.locator(LIST).first();
    await list.hover();
    await page.mouse.wheel(0, -400);
    await page.waitForTimeout(300);
    const before = await scrollTop(page);

    await queueMessage(page, 'Second thought');
    await page.waitForTimeout(500);
    expect(await scrollTop(page)).toBe(before);
  });

  test('edit changes the text and delete removes the message', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 2);
    await queueMessage(page, 'Draft thought');
    await queueMessage(page, 'Other thought');

    const first = page.getByTestId('queued-message').filter({ hasText: 'Draft thought' });
    await first.getByRole('button', { name: 'Edit message' }).click();
    await page.getByLabel('Edit the waiting message').fill('Better thought');
    await page.getByRole('button', { name: 'Save' }).click();
    await expect(page.getByTestId('queued-message').filter({ hasText: 'Better thought' })).toBeVisible();

    await page.getByTestId('queued-message').filter({ hasText: 'Other thought' }).getByRole('button', { name: 'Delete message' }).click();
    await expect(page.getByText('Other thought')).toHaveCount(0);
    expect(stub.items.map((i) => i.text)).toEqual(['Better thought']);
  });

  test('after Stop the messages are drafts, and nothing starts until the owner sends them', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 3);
    await queueMessage(page, 'Waits behind a stopped turn');

    // The server ended the turn after Stop: the message became a draft, and it says so.
    stub.items = stub.items.map((i) => ({ ...i, state: 'draft' as const }));
    stub.turnOpen = false;
    pushFrame(s, { type: 'CANCELLED', data: {} });
    pushState(s, 'queued_messages', { items: stub.items });
    pushDone(s);

    const card = page.getByTestId('queued-message');
    await expect(card).toContainText('Not sent');
    await expect(page.getByRole('button', { name: 'Send the message' })).toBeVisible();
    // No turn started by itself: the composer shows Send, not Stop.
    await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);

    await page.getByRole('button', { name: 'Send the message' }).click();
    await expect.poll(() => stub.calls.filter((c) => c === 'POST /send').length).toBe(1);
  });

  test('the queued turn starts: the message goes to the top when the owner is at the end', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub, 0);
    pushText(s, 1);
    await queueMessage(page, 'Please also compare the options');
    await page.waitForTimeout(300);

    // The turn ends well. The server takes the waiting message and starts the next turn.
    pushDone(s);
    stub.items = [];
    pushState(s, 'queue_turn_started', { trace_id: 'trace-q', text: 'Please also compare the options', items: [] });
    pushText(s, 6);
    await page.waitForTimeout(700);

    await expect(page.getByTestId('queued-message')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Stop generating' })).toBeVisible();
    // The sent message is a user message of the transcript, near the top of the list.
    expect(await topFraction(page, 'Please also compare the options')).toBeLessThan(0.3);
  });

  test('the queued turn starts: nothing moves when the owner has scrolled away', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 8);
    await queueMessage(page, 'Follow-up question');
    pushDone(s);
    await page.waitForTimeout(300);
    const list = page.locator(LIST).first();
    await list.hover();
    await page.mouse.wheel(0, -1500);
    await page.waitForTimeout(400);
    const before = await scrollTop(page);

    stub.items = [];
    pushState(s, 'queue_turn_started', { trace_id: 'trace-q', text: 'Follow-up question', items: [] });
    pushText(s, 4);
    await page.waitForTimeout(700);

    expect(await scrollTop(page)).toBe(before);
    await expect(page.getByRole('button', { name: 'Stop generating' })).toBeVisible();
  });

  test('a reload shows the messages that wait on the server', async ({ page }) => {
    const stub = new QueueStub();
    stub.items = [
      { id: 'm9', client_msg_id: 'client-m9', text: 'Kept on the server', attachments: [], state: 'draft', created_at: '' },
    ];
    stub.turnOpen = false;
    await stubRest(page);
    await stubQueue(page, stub);
    await stubHistory(page, 2);
    await stubSockets(page);
    await page.goto(CHAT_URL);
    await expect(page.getByTestId('queued-message').filter({ hasText: 'Kept on the server' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Send the message' })).toBeVisible();
  });

  test('with the feature off the composer shows Stop alone', async ({ page }) => {
    const stub = new QueueStub();
    stub.enabled = false;
    await openAndSend(page, stub, 0);
    await expect(page.getByRole('button', { name: 'Stop generating' })).toBeVisible();
    await expect(queueSend(page)).toHaveCount(0);
  });

  test('a send that the server refuses because a turn runs goes to the queue', async ({ page }) => {
    const stub = new QueueStub();
    stub.turnOpen = true;
    await stubRest(page);
    await stubQueue(page, stub);
    await stubSockets(page);
    // The page believes no turn runs, and the server holds one.
    await page.route(`${BACKEND}/chat/stream`, (route) =>
      route.fulfill({ status: 409, headers: CORS, json: { detail: 'turn_running' } }),
    );
    await page.goto(CHAT_URL);
    await page.locator(LIST).first().waitFor();
    await page.fill('[placeholder="Message Seshat..."]', 'Sent too early');
    await page.click('[aria-label="Send message"]');
    await expect(page.getByTestId('queued-message').filter({ hasText: 'Sent too early' })).toBeVisible();
    // It does not stay in the transcript as a sent message, and no error message shows.
    await expect(page.getByText('Sent too early')).toHaveCount(1);
    await expect(page.getByText('Error contacting Seshat')).toHaveCount(0);
  });

  test('a send after the turn ended is sent as an ordinary message', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 1);
    stub.refuse = 'no_turn_running';
    await page.fill('[placeholder="Message Seshat..."]', 'Just too late');
    await queueSend(page).click();
    // The refusal sends it as an ordinary message: it is in the transcript, not in the queue.
    await expect(page.getByTestId('queued-message')).toHaveCount(0);
    await expect(page.getByText('Just too late')).toHaveCount(1);
  });

  test('the real server closes the socket after DONE: the page reconnects and shows the queued turn', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub, 0);
    pushText(s, 1);
    await queueMessage(page, 'Sent while the first answer ran');
    const opened = s.connections.length;

    // The server ends the turn, closes the socket, and starts the next turn. Its events are
    // stored, so the page gets them on the connection that it opens again.
    pushDone(s);
    await s.ws.close();
    stub.items = [];
    await expect.poll(() => s.connections.length, { timeout: 10_000 }).toBeGreaterThan(opened);
    const next: Stream = { ws: s.connections[s.connections.length - 1], seq: s.seq, connections: s.connections };
    pushState(next, 'queue_turn_started', { trace_id: 'trace-q', text: 'Sent while the first answer ran', items: [] });
    pushText(next, 2);

    await expect(page.getByRole('button', { name: 'Stop generating' })).toBeVisible();
    await expect(page.getByTestId('queued-message')).toHaveCount(0);
    await expect(page.getByText('Sent while the first answer ran')).toHaveCount(1);
  });

  test('a failed queue call gives the text back, in front of what the owner typed meanwhile', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 1);
    const box = page.locator('[placeholder="Message Seshat..."]');
    stub.failStatus = 500;
    stub.delayMs = 500;
    await box.fill('The long thought that must not be lost');
    await queueSend(page).click();
    await expect(box).toHaveValue(''); // cleared at the send
    await box.fill('Typed while the call ran');
    await expect(box).toHaveValue(
      'The long thought that must not be lost\n\nTyped while the call ran',
      { timeout: 10_000 },
    );
    await expect(page.getByTestId('queued-message')).toHaveCount(0);
    await expect(page.getByRole('status')).toContainText(/could not keep|connection failed/i);
  });

  test('a queued message carries the time zone of the send', async ({ page }) => {
    const stub = new QueueStub();
    const s = await openAndSend(page, stub);
    pushText(s, 1);
    await queueMessage(page, 'Where I am now');
    expect(typeof stub.bodies[0].client_timezone).toBe('string');
    expect(stub.bodies[0]).not.toHaveProperty('client_position'); // no consent in this page
  });

  test('Stop and Queue are 44 px, 16 px apart, look different, and fit at 390 px with the pickers', async ({ page }) => {
    const stub = new QueueStub();
    await openAndSend(page, stub, 0);
    const stop = page.getByRole('button', { name: 'Stop generating' });
    const queueButton = queueSend(page);
    await expect(stop).toBeVisible();
    const [a, b, model, effort, attach] = await Promise.all([
      stop.boundingBox(),
      queueButton.boundingBox(),
      page.getByRole('button', { name: 'Choose model' }).boundingBox(),
      page.getByRole('button', { name: 'Choose Seshat effort' }).boundingBox(),
      page.getByRole('button', { name: 'Attach file' }).boundingBox(),
    ]);
    for (const box of [a, b, model, effort, attach]) expect(box).not.toBeNull();
    expect(a!.width).toBeGreaterThanOrEqual(44);
    expect(a!.height).toBeGreaterThanOrEqual(44);
    expect(b!.width).toBeGreaterThanOrEqual(44);
    expect(b!.height).toBeGreaterThanOrEqual(44);
    expect(b!.x - (a!.x + a!.width)).toBeGreaterThanOrEqual(16);
    // Everything stays inside the 390 px width and nothing overlaps the buttons.
    expect(b!.x + b!.width).toBeLessThanOrEqual(390);
    expect(effort!.x + effort!.width).toBeLessThanOrEqual(a!.x);
    expect(attach!.x + attach!.width).toBeLessThanOrEqual(a!.x);
    expect(model!.x + model!.width).toBeLessThanOrEqual(effort!.x + 1);
    // Stop is an outline in red, and Queue is a filled dark circle.
    const look = async (loc: typeof stop) =>
      loc.evaluate((el) => {
        const cs = getComputedStyle(el);
        return { bg: cs.backgroundColor, border: cs.borderTopColor, borderWidth: cs.borderTopWidth };
      });
    const stopLook = await look(stop);
    const queueLook = await look(queueButton);
    expect(stopLook.bg).toBe('rgba(0, 0, 0, 0)');
    expect(stopLook.border).toMatch(/rgb\(220, 38, 38\)/);
    expect(queueLook.bg).not.toBe('rgba(0, 0, 0, 0)');
    await page.screenshot({ path: 'test-results/fre1997-composer-390.png' });
  });

  test('the longest model name still leaves room for Stop and Queue at 390 px', async ({ page }) => {
    const stub = new QueueStub();
    await openAndSend(page, stub, 0);
    // The label is the key of the deployment. Give it the longest text that the picker allows.
    await page
      .getByRole('button', { name: 'Choose model' })
      .locator('span.truncate')
      .evaluate((el) => {
        el.textContent = 'qwen-3-30b-a3b-instruct-2507-local-long-name';
      });
    await expect(page.getByRole('button', { name: 'Choose model' })).toContainText('qwen');
    const container = await page.getByTestId('composer-container').boundingBox();
    const [model, effort, attach, stop, queueButton] = await Promise.all([
      page.getByRole('button', { name: 'Choose model' }).boundingBox(),
      page.getByRole('button', { name: 'Choose Seshat effort' }).boundingBox(),
      page.getByRole('button', { name: 'Attach file' }).boundingBox(),
      page.getByRole('button', { name: 'Stop generating' }).boundingBox(),
      queueSend(page).boundingBox(),
    ]);
    expect(queueButton!.x + queueButton!.width).toBeLessThanOrEqual(container!.x + container!.width);
    expect(model!.x).toBeGreaterThanOrEqual(container!.x);
    expect(model!.x + model!.width).toBeLessThanOrEqual(effort!.x + 1);
    expect(effort!.x + effort!.width).toBeLessThanOrEqual(attach!.x + 1);
    expect(attach!.x + attach!.width).toBeLessThanOrEqual(stop!.x);
    expect(stop!.width).toBeGreaterThanOrEqual(44);
    expect(queueButton!.x - (stop!.x + stop!.width)).toBeGreaterThanOrEqual(16);
    await page.screenshot({ path: 'test-results/fre1997-composer-390-long-model.png' });
  });
});
