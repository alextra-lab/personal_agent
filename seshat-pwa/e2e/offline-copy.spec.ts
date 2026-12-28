/**
 * Playwright e2e tests for reading conversations with no connection (FRE-2025).
 *
 * The backend is a fake in this file (no live server, no live gateway). It can go offline, answer
 * slowly, send the page of a login in place of data, and show another user. The app runs for real:
 * the service worker, IndexedDB, and the drawer with its taps, as the owner uses it.
 */

import { test, expect, type BrowserContext, type Page, type Route, type WebSocketRoute } from '@playwright/test';

const BACKEND = 'http://localhost:9000';
const USER_A = '00000000-0000-0000-0000-00000000000a';
const USER_B = '00000000-0000-0000-0000-00000000000b';
const C1 = '00000000-0000-0000-0000-0000000000c1';
const C2 = '00000000-0000-0000-0000-0000000000c2';
const C3 = '00000000-0000-0000-0000-0000000000c3';
const C4 = '00000000-0000-0000-0000-0000000000c4';
const COPY_FLAG = 'seshat.offlineCopy.v1';

interface Message {
  role: string;
  content: string;
  timestamp: string;
  trace_id?: string;
}

const NOW = new Date().toISOString();
const ask = (n: string, text: string): Message => ({ role: 'user', content: text, timestamp: NOW, trace_id: `trace-${n}` });
const answer = (n: string, text: string): Message => ({ role: 'assistant', content: text, timestamp: NOW, trace_id: `trace-${n}` });

/** The fake gateway. */
class Backend {
  online = true;
  user = USER_A;
  /** `data` answers with data. `redirect` and `html` are the ways that a login that ran out answers. */
  mode: 'data' | 'redirect' | 'html' = 'data';
  messageDelayMs = 0;
  conversations = new Map<string, { title: string; messages: Message[]; outline?: unknown[] }>();
  messageCalls = 0;
  /** The sockets that the page opened, in order. A live turn is played on the last one. */
  sockets: WebSocketRoute[] = [];
  /** The conversation that a live turn belongs to. */
  turnSession = C1;

  add(id: string, title: string, messages: Message[], outline?: unknown[]) {
    this.conversations.set(id, { title, messages, outline });
  }

  async install(page: Page): Promise<void> {
    await page.route(`${BACKEND}/**`, (route) => void this.handle(route));
    await page.routeWebSocket(/ws:\/\/localhost:9000\/ws\/.*/, (ws) => {
      this.sockets.push(ws);
      ws.onMessage((raw) => {
        const msg = JSON.parse(typeof raw === 'string' ? raw : raw.toString()) as Record<string, unknown>;
        if (msg.type === 'CONNECT' && msg.attach === true) {
          ws.send(JSON.stringify({ type: 'REPLAY_COMPLETE', seq: null, last_seq: 0, turn_in_flight: false }));
        }
      });
    });
  }

  private async handle(route: Route): Promise<void> {
    if (!this.online) return route.abort('internetdisconnected');
    const url = new URL(route.request().url());
    const path = url.pathname;
    const isData = /^\/api\/(v1\/(me|sessions)|sessions\/)/.test(path);
    if (isData && this.mode === 'redirect') {
      return route.fulfill({ status: 302, headers: { location: 'https://login.example.test/' } });
    }
    if (isData && this.mode === 'html') {
      return route.fulfill({ status: 200, contentType: 'text/html', body: '<html><body>Sign in</body></html>' });
    }
    if (path === '/chat/stream' && route.request().method() === 'POST') {
      // A live turn: the question is stored by the server at once.
      const text = new URLSearchParams(route.request().postData() ?? '').get('message') ?? '';
      this.conversations.get(this.turnSession)?.messages.push(ask('live', text));
      return route.fulfill({ status: 200, json: {} });
    }
    if (path === '/api/v1/me') return route.fulfill({ json: { user_id: this.user } });
    if (path === '/api/v1/sessions') {
      return route.fulfill({
        json: [...this.conversations].map(([id, c]) => ({
          session_id: id,
          created_at: NOW,
          last_active_at: NOW,
          mode: 'NORMAL',
          channel: null,
          primary_selection: '',
          selection_provenance: '',
          message_count: c.messages.length,
          title: c.title,
          turn_count: c.messages.length / 2,
        })),
      });
    }
    const messages = /^\/api\/v1\/sessions\/([^/]+)\/messages$/.exec(path);
    if (messages) {
      this.messageCalls++;
      if (this.messageDelayMs > 0) await new Promise((r) => setTimeout(r, this.messageDelayMs));
      const c = this.conversations.get(messages[1]);
      return c ? route.fulfill({ json: c.messages }) : route.fulfill({ status: 404, body: 'not found' });
    }
    const session = /^\/api\/v1\/sessions\/([^/]+)$/.exec(path);
    if (session) {
      const c = this.conversations.get(session[1]);
      return c
        ? route.fulfill({ json: { session_id: session[1], title: c.title, turn_count: c.messages.length / 2, visibility: 'private', created_at: NOW, last_active_at: NOW } })
        : route.fulfill({ status: 404, body: 'not found' });
    }
    const outline = /^\/api\/sessions\/([^/]+)\/outline$/.exec(path);
    if (outline) {
      const c = this.conversations.get(outline[1]);
      return route.fulfill({ json: { items: c?.outline ?? [] } });
    }
    return route.fulfill({ status: 404, body: 'not found' });
  }

  /** A frame of a live turn, as the server sends it. */
  async frame(payload: object): Promise<void> {
    await expect.poll(() => this.sockets.length).toBeGreaterThan(0);
    this.sockets[this.sockets.length - 1].send(JSON.stringify({ session_id: this.turnSession, ...payload }));
  }

  /** The server stores the answer of the live turn, and the turn ends. */
  async finishTurn(text: string): Promise<void> {
    this.conversations.get(this.turnSession)?.messages.push(answer('live', text));
    await this.frame({ type: 'DONE', seq: null, trace_id: 'trace-live' });
  }

  /** Go offline for the page and the fake. */
  async setOnline(context: BrowserContext, online: boolean): Promise<void> {
    this.online = online;
    await context.setOffline(!online);
  }
}

function standardBackend(): Backend {
  const b = new Backend();
  b.add(C1, 'Invented harbours', [ask('1', 'What is an invented harbour?'), answer('1', 'A made-up port by the sea.')]);
  b.add(C2, 'Invented lighthouses', [ask('2', 'Why does a lighthouse blink?'), answer('2', 'It tells ships which light it is.')]);
  b.add(C3, 'Invented tides', [ask('3', 'What moves the tide?'), answer('3', 'The pull of the moon.')]);
  b.add(C4, 'Never opened', [ask('4', 'This one was never opened.'), answer('4', 'So it has no copy.')]);
  return b;
}

/** Turn the copy on for this device, as Settings does (the default is off outside iOS). */
async function copyOn(page: Page): Promise<void> {
  await page.addInitScript((flag) => {
    if (!sessionStorage.getItem('seshat-test-flag-set')) localStorage.setItem(flag, 'on');
  }, COPY_FLAG);
}

/** Wait until the service worker controls the page, so that the next load can run with no network. */
async function controlled(page: Page): Promise<void> {
  await page.evaluate(async () => {
    await navigator.serviceWorker.ready;
    if (!navigator.serviceWorker.controller) {
      await new Promise<void>((resolve) => navigator.serviceWorker.addEventListener('controllerchange', () => resolve(), { once: true }));
    }
  });
}

const storedIds = (page: Page) =>
  page.evaluate(
    () =>
      new Promise<string[]>((resolve) => {
        const req = indexedDB.open('seshat-copy');
        req.onerror = () => resolve([]);
        req.onsuccess = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains('conversations')) return resolve([]);
          const get = db.transaction('conversations').objectStore('conversations').getAllKeys();
          get.onsuccess = () => resolve(get.result as string[]);
        };
      }),
  );

/** The texts of the stored copy of a conversation, in order. */
const storedTexts = (page: Page, id: string) =>
  page.evaluate(
    (key) =>
      new Promise<string[]>((resolve) => {
        const req = indexedDB.open('seshat-copy');
        req.onerror = () => resolve([]);
        req.onsuccess = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains('conversations')) return resolve([]);
          const get = db.transaction('conversations').objectStore('conversations').get(key);
          get.onsuccess = () => resolve(((get.result?.messages ?? []) as { content: string }[]).map((m) => m.content));
        };
      }),
    id,
  );

/** Open a conversation through the drawer, as a tap of the owner. */
async function openThroughDrawer(page: Page, title: string): Promise<void> {
  await page.getByRole('button', { name: 'Open session list' }).tap();
  await page.getByText(title, { exact: true }).tap();
}

test.describe('Read conversations with no connection (FRE-2025)', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('open three, go offline, reload: the list and the three texts are readable, the composer is off, the line shows the time', async ({
    page,
    context,
  }) => {
    const backend = standardBackend();
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await controlled(page);
    // One more load with the worker in control, so that the files of the app are kept, as after any use.
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await openThroughDrawer(page, 'Invented lighthouses');
    await expect(page.getByText('It tells ships which light it is.')).toBeVisible();
    await openThroughDrawer(page, 'Invented tides');
    await expect(page.getByText('The pull of the moon.')).toBeVisible();
    await expect.poll(() => storedIds(page)).toHaveLength(3);

    await backend.setOnline(context, false);
    await page.reload();

    await expect(page.getByText('The pull of the moon.')).toBeVisible();
    await expect(page.getByTestId('copy-line')).toContainText(/^Offline\. Saved today at \d\d:\d\d\.$/);
    await expect(page.getByRole('button', { name: 'Send message' })).toBeDisabled();
    await page.getByRole('textbox').fill('typed while offline');

    // The list, as last seen. The conversation with no copy is greyed out.
    await page.getByRole('button', { name: 'Open session list' }).tap();
    await expect(page.getByTestId('list-offline-line')).toBeVisible();
    await expect(page.getByText('Never opened', { exact: true }).locator('xpath=ancestor::button')).toBeDisabled();
    // The other two open by a tap, and read.
    await page.getByText('Invented harbours', { exact: true }).tap();
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await page.getByRole('button', { name: 'Open session list' }).tap();
    await page.getByText('Invented lighthouses', { exact: true }).tap();
    await expect(page.getByText('It tells ships which light it is.')).toBeVisible();

    // Back online: the page updates by itself, and the line goes.
    backend.add(C2, 'Invented lighthouses', [
      ask('2', 'Why does a lighthouse blink?'),
      answer('2', 'It tells ships which light it is.'),
      ask('5', 'And a foghorn?'),
      answer('5', 'A foghorn is for fog.'),
    ]);
    await backend.setOnline(context, true);
    await page.evaluate(() => window.dispatchEvent(new Event('online')));
    await expect(page.getByText('A foghorn is for fog.')).toBeVisible();
    await expect(page.getByTestId('copy-line')).toHaveCount(0);
    await expect(page.getByRole('textbox')).toBeEnabled();
  });

  /** Open C1 with the worker in control, as after any use, and send one question. */
  async function startLiveTurn(page: Page, backend: Backend, question: string): Promise<void> {
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await controlled(page);
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await expect.poll(() => storedTexts(page, C1)).toHaveLength(2);
    await page.getByRole('textbox').fill(question);
    await page.getByRole('button', { name: 'Send message' }).click();
  }

  test('a turn ends, the connection goes, the page reloads: the last question and answer are there', async ({
    page,
    context,
  }) => {
    const backend = standardBackend();
    await startLiveTurn(page, backend, 'Why do tides rise?');
    await backend.frame({ type: 'TEXT_DELTA', seq: 1, data: { text: 'The moon pulls the sea.' } });
    await expect(page.getByText('The moon pulls the sea.')).toBeVisible();
    await backend.finishTurn('The moon pulls the sea.');
    await expect.poll(() => storedTexts(page, C1)).toHaveLength(4);

    await backend.setOnline(context, false);
    await page.reload();
    await expect(page.getByText('Why do tides rise?')).toBeVisible();
    await expect(page.getByText('The moon pulls the sea.')).toBeVisible();
    await expect(page.getByTestId('copy-line')).toContainText('Offline. Saved today at');
  });

  test('the connection goes before the turn ends and the server cannot be read: the page is stored, and the reload shows both', async ({
    page,
    context,
  }) => {
    const backend = standardBackend();
    await startLiveTurn(page, backend, 'Why do tides rise?');
    await backend.frame({ type: 'TEXT_DELTA', seq: 1, data: { text: 'The moon pulls the sea.' } });
    await expect(page.getByText('The moon pulls the sea.')).toBeVisible();
    await backend.setOnline(context, false);
    await backend.finishTurn('The moon pulls the sea.');
    await expect.poll(() => storedTexts(page, C1)).toEqual([
      'What is an invented harbour?',
      'A made-up port by the sea.',
      'Why do tides rise?',
      'The moon pulls the sea.',
    ]);

    await page.reload();
    await expect(page.getByText('Why do tides rise?')).toBeVisible();
    await expect(page.getByText('The moon pulls the sea.')).toBeVisible();
  });

  test('the connection drops during an answer, the page reloads: the question is there', async ({ page, context }) => {
    const backend = standardBackend();
    await startLiveTurn(page, backend, 'Why do tides rise?');
    await backend.frame({ type: 'TEXT_DELTA', seq: 1, data: { text: 'The moon pu' } });
    await expect(page.getByText('The moon pu')).toBeVisible();
    await expect.poll(() => storedTexts(page, C1)).toContain('Why do tides rise?');

    await backend.setOnline(context, false);
    await page.reload();
    await expect(page.getByText('Why do tides rise?')).toBeVisible();
    await expect(page.getByTestId('copy-line')).toBeVisible();
  });

  test('a failed load with no copy shows an error with a retry, never a new conversation', async ({ page, context }) => {
    const backend = standardBackend();
    await backend.install(page);
    // The copy is off here: the rule holds on every platform.
    await page.goto(`/c/${C1}`);
    await controlled(page);
    // One more load with the worker in control, so that the shell is kept for the start with no network.
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await backend.setOnline(context, false);
    await page.reload();

    await expect(page.getByTestId('load-failed')).toBeVisible();
    await expect(page.getByText('Ask Seshat anything...')).toHaveCount(0);
    // A retry with no connection fails again, and the page stays on the error.
    await page.getByRole('button', { name: 'Try again' }).tap();
    await expect(page.getByTestId('load-failed')).toBeVisible();
    // The connection comes back: the page loads by itself.
    await backend.setOnline(context, true);
    await page.evaluate(() => window.dispatchEvent(new Event('online')));
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await expect(page.getByTestId('load-failed')).toHaveCount(0);
    expect(await storedIds(page)).toEqual([]);
  });

  test('with a copy, the text is on the page before the answer of a slow server', async ({ page }) => {
    const backend = standardBackend();
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await expect.poll(() => storedIds(page)).toHaveLength(1);

    backend.messageDelayMs = 4000;
    const callsBefore = backend.messageCalls;
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible({ timeout: 2500 });
    // The server had not answered yet.
    await expect(page.getByTestId('copy-line')).toHaveCount(0);
    await expect.poll(() => backend.messageCalls).toBeGreaterThan(callsBefore);
  });

  test('a new message from another device appears after the refresh, with no double and no jump', async ({ page }) => {
    const backend = new Backend();
    const long: Message[] = [];
    for (let i = 0; i < 12; i++) {
      long.push(ask(`l${i}`, `Earlier question ${i}`));
      long.push(answer(`l${i}`, `Earlier answer ${i}. `.repeat(60)));
    }
    backend.add(C1, 'A long one', long);
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await expect(page.getByText('Earlier question 11', { exact: true })).toBeVisible();
    await expect.poll(() => storedIds(page)).toHaveLength(1);

    backend.add(C1, 'A long one', [...long, ask('new', 'Asked on the other device'), answer('new', 'Answered on the other device')]);
    // The server answers late. The owner reads the middle of the copy meanwhile.
    backend.messageDelayMs = 2500;
    await page.reload();
    await expect(page.getByText('Earlier question 11', { exact: true })).toBeAttached();
    await expect(page.getByText('Answered on the other device')).toHaveCount(0);
    const list = page.locator('main main');
    await list.evaluate((el) => (el.scrollTop = 600));
    const before = await list.evaluate((el) => el.scrollTop);
    expect(before).toBeGreaterThan(0);
    await expect(page.getByText('Answered on the other device')).toBeAttached({ timeout: 6000 });
    expect(await list.evaluate((el) => el.scrollTop)).toBe(before);
    await expect(page.getByText('Earlier question 11', { exact: true })).toHaveCount(1);
    await expect(page.getByText('Asked on the other device', { exact: true })).toHaveCount(1);
  });

  test('a second user on the same device sees nothing of the first, also offline', async ({ page, context }) => {
    const backend = standardBackend();
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await controlled(page);
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await expect.poll(() => storedIds(page)).toHaveLength(1);

    // Another person signs in on this device. The server shows no conversation of the first user.
    backend.user = USER_B;
    backend.conversations.clear();
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toHaveCount(0);
    await expect.poll(() => storedIds(page)).toEqual([]);

    await backend.setOnline(context, false);
    await page.reload();
    await expect(page.getByText('A made-up port by the sea.')).toHaveCount(0);
    await expect(page.getByTestId('load-failed')).toBeVisible();
    await page.getByRole('button', { name: 'Open session list' }).tap();
    await expect(page.getByText('Invented harbours')).toHaveCount(0);
  });

  for (const mode of ['redirect', 'html'] as const) {
    test(`a login that ran out (${mode}) is not offline, keeps the copy, and is never stored as data`, async ({ page }) => {
      const backend = standardBackend();
      await backend.install(page);
      await copyOn(page);
      await page.goto(`/c/${C1}`);
      await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
      await expect.poll(() => storedIds(page)).toHaveLength(1);

      backend.mode = mode;
      await page.reload();
      await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible();
      await expect(page.getByText(/Offline/)).toHaveCount(0);
      await expect(page.getByText('Sign in', { exact: true }).first()).toBeVisible();
      expect(await storedIds(page)).toEqual([C1]);
      // The page of the login is not in the copy.
      const dump = await page.evaluate(
        () =>
          new Promise<string>((resolve) => {
            const open = indexedDB.open('seshat-copy');
            open.onsuccess = () => {
              const all = open.result.transaction('conversations').objectStore('conversations').getAll();
              all.onsuccess = () => resolve(JSON.stringify(all.result));
            };
          }),
      );
      expect(dump).not.toContain('<html>');
    });
  }

  test('the 51st conversation removes the oldest copy', async ({ page }) => {
    const backend = new Backend();
    const ids: string[] = [];
    for (let i = 1; i <= 51; i++) {
      const id = `00000000-0000-0000-0000-${String(i).padStart(12, '0')}`;
      ids.push(id);
      backend.add(id, `Conversation ${i}`, [ask(`${i}`, `Question ${i}`), answer(`${i}`, `Answer ${i}`)]);
    }
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${ids[0]}`);
    await expect(page.getByText('Answer 1', { exact: true })).toBeVisible();
    for (let i = 1; i < 51; i++) {
      await page.evaluate((id) => {
        history.pushState({}, '', `/c/${id}`);
      }, ids[i]);
      await page.goto(`/c/${ids[i]}`);
      await expect(page.getByText(`Answer ${i + 1}`, { exact: true })).toBeVisible();
      // The write of the copy ends before the next page opens.
      await expect.poll(async () => (await storedIds(page)).includes(ids[i])).toBe(true);
    }
    const kept = await storedIds(page);
    expect(kept).toHaveLength(50);
    expect(kept).not.toContain(ids[0]);
    expect(kept).toContain(ids[50]);
  });

  test('the outline and its links work on the copy', async ({ page, context }) => {
    const backend = new Backend();
    const messages: Message[] = [];
    for (let i = 0; i < 8; i++) {
      messages.push(ask(`o${i}`, `Earlier question ${i}`));
      messages.push(answer(`o${i}`, `Earlier answer ${i}. `.repeat(50)));
    }
    backend.add(C1, 'With an outline', messages, [
      { text: 'Harbours', done: true, turn: 'trace-o2', sub: [] },
      { text: 'Open topic', done: false, sub: [] },
    ]);
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await controlled(page);
    await page.reload();
    await expect(page.getByText('Earlier question 7', { exact: true })).toBeAttached();
    await expect.poll(() => storedIds(page)).toHaveLength(1);
    // The outline is saved after its own read. Wait for the record to hold it.
    await expect
      .poll(() =>
        page.evaluate(
          () =>
            new Promise<boolean>((resolve) => {
              const open = indexedDB.open('seshat-copy');
              open.onsuccess = () => {
                const all = open.result.transaction('conversations').objectStore('conversations').getAll();
                all.onsuccess = () => resolve(JSON.stringify(all.result).includes('Harbours'));
              };
            }),
        ),
      )
      .toBe(true);

    await backend.setOnline(context, false);
    await page.reload();
    await expect(page.getByTestId('copy-line')).toBeVisible();
    await page.getByRole('button', { name: 'Outline', exact: true }).tap();
    await page.getByTestId('outline-jump').filter({ hasText: 'Harbours' }).tap();
    const question = page
      .locator('[data-message-id]')
      .filter({ has: page.getByText('Earlier question 2', { exact: true }) });
    await expect(question).toHaveClass(/outline-flash/);
  });

  test('the Settings part: the number, the size, and the delete button', async ({ page }) => {
    const backend = standardBackend();
    await backend.install(page);
    await copyOn(page);
    await page.goto(`/c/${C1}`);
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await expect.poll(() => storedIds(page)).toHaveLength(1);

    await page.goto('/settings');
    const section = page.getByTestId('offline-copy-setting');
    await expect(section).toBeVisible();
    await expect(section.getByTestId('offline-copy-stats')).toContainText('1 conversation,');
    await section.getByRole('button', { name: 'Delete saved conversations from this device' }).click();
    await expect(section.getByTestId('offline-copy-stats')).toContainText('0 conversations');
    expect(await storedIds(page)).toEqual([]);
  });

  test('a browser with no IndexedDB works as today, with no error on the page', async ({ page }) => {
    const backend = standardBackend();
    await backend.install(page);
    await copyOn(page);
    await page.addInitScript(() => {
      Object.defineProperty(window, 'indexedDB', {
        value: {
          open: () => {
            throw new DOMException('A mutation operation was attempted on a database that did not allow mutations.', 'InvalidStateError');
          },
        },
      });
    });
    await page.goto(`/c/${C1}`);
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await expect(page.getByTestId('load-failed')).toHaveCount(0);
    await expect(page.getByTestId('copy-line')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Send message' })).toBeVisible();
  });
});

test.describe('Where the copy is on by default (FRE-2025)', () => {
  const IPHONE_UA =
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1';
  const IPAD_AS_MAC_UA =
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15';

  async function keptAfterOpening(page: Page): Promise<number> {
    const backend = standardBackend();
    await backend.install(page);
    await page.goto(`/c/${C1}`);
    await expect(page.getByText('A made-up port by the sea.')).toBeVisible();
    await page.waitForTimeout(1500);
    return (await storedIds(page)).length;
  }

  test.describe('an iPhone', () => {
    test.use({ userAgent: IPHONE_UA, viewport: { width: 390, height: 844 } });
    test('keeps a copy with no choice made', async ({ page }) => {
      expect(await keptAfterOpening(page)).toBe(1);
    });
  });

  test.describe('an iPad that reports itself as a Mac, with touch points', () => {
    test.use({ userAgent: IPAD_AS_MAC_UA, hasTouch: true, viewport: { width: 820, height: 1180 } });
    test('keeps a copy with no choice made', async ({ page }) => {
      await page.addInitScript(() => {
        Object.defineProperty(navigator, 'platform', { get: () => 'MacIntel' });
        Object.defineProperty(navigator, 'maxTouchPoints', { get: () => 5 });
      });
      expect(await keptAfterOpening(page)).toBe(1);
    });
  });

  test.describe('a desktop browser', () => {
    test('keeps nothing with no choice made', async ({ page }) => {
      expect(await keptAfterOpening(page)).toBe(0);
    });
  });

  test.describe('a Mac with no touch points', () => {
    test.use({ userAgent: IPAD_AS_MAC_UA });
    test('keeps nothing with no choice made', async ({ page }) => {
      expect(await keptAfterOpening(page)).toBe(0);
    });
  });
});
