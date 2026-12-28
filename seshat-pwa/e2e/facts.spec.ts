/**
 * Playwright e2e for the facts check at 390 x 844, the size of an iPhone (FRE-2011, FRE-2010).
 *
 * Runs against the production bundle (see playwright.config.ts). The backend is a fake: page.route() answers the
 * routes of `src/lib/facts.ts` in memory. Invented data only.
 *
 * What it proves, which jsdom cannot: the header keeps its height with the icon, the lock and a long title; the
 * icon target is 44 px; the red and green text reach 4.5:1 on their tints in both themes; a mark sits in the
 * rendered answer without breaking a link; text of the server never runs; the selection flow keeps the text on
 * a tap; the whole thing is absent with the server switch off.
 *
 * Screenshots go to E2E_SHOTS (a folder), when it is set.
 */

import { test, expect, type Page } from '@playwright/test';
import { contrastRatio, stubWebSocket, TEST_SESSION } from './helpers';

const BACKEND = 'http://localhost:9000';
const CHAT_URL = `/c/${TEST_SESSION}`;
const SHOTS = process.env.E2E_SHOTS;
const TITLE = 'A very long conversation title about the history of the tower in the city of lights';

const ANSWER = [
  'The company of Gustave Eiffel built the tower for the World Fair of 1889 [source 1](https://example.org/tower).',
  '',
  'It was not made to last. The permit was for 10 years only. Its use for radio saved it.',
  '',
  'It was the tallest structure in the world until 1931, when a skyscraper in New York passed it.',
  '',
  'It stands on the Champ de Mars and millions of people visit it every year. It is painted again every seven years, by hand, in three shades.',
].join('\n');

const EVIL = '<img src=x onerror="window.__pwned=1">';

interface Item {
  id: string;
  statement: string;
  quote: string;
  start: number | null;
  end: number | null;
  verdict: string;
  found: string | null;
  sources: { title: string; url: string; site: string }[];
  decision: string;
  decided_at: string | null;
  correction: string | null;
  main: boolean;
  origin: 'auto' | 'ask';
}

function item(id: string, quote: string, fields: Partial<Item> = {}): Item {
  const start = ANSWER.indexOf(quote);
  return {
    id,
    statement: `Statement ${id}`,
    quote,
    start: start === -1 ? null : start,
    end: start === -1 ? null : start + quote.length,
    verdict: 'wrong',
    found: `found ${id}`,
    sources: [{ title: `Source of ${id}`, url: `https://example.org/${id}`, site: 'example.org' }],
    decision: 'open',
    decided_at: null,
    correction: null,
    main: false,
    origin: 'auto',
    ...fields,
  };
}

interface Fake {
  items: Item[];
  checkState: 'running' | 'done';
  /** FRE-2031: statements that wait for a round. With a number above 0 the running check shows its items. */
  pending?: number;
  lookup: string;
  /** `off`: the server answers enabled false (the switch is off). `404`: every route answers 404. */
  switch: 'on' | 'off' | '404';
  posts: { path: string; body: unknown }[];
  checkAnswer: Item;
  /** The check on demand takes this many list requests before it is done. */
  runningPolls: number;
  /** POST /check answers 409 private_text until the body has confirm_private. */
  privateText: boolean;
  /** FRE-2017: the answers without a finished check, the progress of the run, and the pause of the day. */
  unchecked: { count: number; max_usd: number };
  run: { total: number; done: number; stopped: string | null; active: boolean } | null;
  paused: string | null;
}

async function setup(page: Page, fake: Fake, opts: { title?: string } = {}): Promise<void> {
  const now = new Date().toISOString();
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}/messages*`, (route) =>
    route.fulfill({
      json: [
        { role: 'user', content: 'Tell me the short history of the Eiffel Tower.', timestamp: now },
        { role: 'assistant', content: ANSWER, timestamp: now, trace_id: 'trace-1' },
      ],
    }),
  );
  await page.route(`${BACKEND}/api/v1/sessions/${TEST_SESSION}`, (route) =>
    route.fulfill({
      json: {
        session_id: TEST_SESSION,
        title: opts.title ?? 'The Eiffel Tower',
        turn_count: 1,
        visibility: 'private',
        created_at: now,
        last_active_at: now,
      },
    }),
  );
  await page.route(`${BACKEND}/api/v1/sessions?*`, (route) =>
    route.fulfill({ json: [{ session_id: TEST_SESSION, title: 'The Eiffel Tower', turn_count: 1, created_at: now, last_active_at: now, mode: 'NORMAL', channel: null, message_count: 2 }] }),
  );
  await page.route(`${BACKEND}/chat/stream`, (route) => route.fulfill({ status: 200, body: '' }));
  let polls = 0;
  const wire = (state: string, items: Item[]) => ({ id: 'c1', session_id: TEST_SESSION, message_id: 'trace-1', state, reason: '', searches: 1, created_at: now, finished_at: state === 'done' ? now : null, items, pending: state === 'running' ? (fake.pending ?? 0) : 0, listed: 0, rounds: 0 });
  await page.route(`${BACKEND}/api/facts**`, async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.slice('/api/facts'.length);
    const limits = { searches_per_answer: 12, daily_usd: null, spent_usd: 0, paused: fake.paused };
    if (fake.switch === '404') return route.fulfill({ status: 404, json: { detail: 'not found' } });
    if (fake.switch === 'off') {
      if (req.method() === 'GET' && path === '/settings') return route.fulfill({ json: { enabled: false, lookup: 'off', options: [] } });
      if (req.method() === 'GET' && path === '/open') return route.fulfill({ json: { enabled: false, lookup: 'off', limits: null, total_open: 0, sessions: [] } });
      if (req.method() === 'GET') return route.fulfill({ json: { enabled: false, lookup: 'off', limits: null, checks: [] } });
      return route.fulfill({ status: 404, json: { detail: 'not found' } });
    }
    const body = req.postData() ? (JSON.parse(req.postData()!) as Record<string, string>) : null;
    if (req.method() === 'POST') fake.posts.push({ path, body });
    if (req.method() === 'GET' && path === '') {
      let state = fake.checkState;
      if (polls > 0) {
        polls -= 1;
        state = 'running';
      }
      if (fake.run?.active) {
        fake.run = { ...fake.run, done: fake.run.done + 1, active: fake.run.done + 1 < fake.run.total };
        fake.unchecked = { ...fake.unchecked, count: fake.unchecked.count - 1 };
      }
      return route.fulfill({
        json: {
          enabled: true,
          lookup: fake.lookup,
          limits,
          checks: fake.items.length || state === 'running' ? [wire(state, state === 'done' || (fake.pending ?? 0) > 0 ? fake.items : [])] : [],
          unchecked: fake.unchecked,
          run: fake.run,
        },
      });
    }
    if (req.method() === 'GET' && path === '/open') {
      const open = fake.items.filter((i) => i.decision === 'open' && i.verdict !== 'confirmed');
      const red = open.filter((i) => i.verdict === 'wrong' || i.verdict === 'values_differ').length;
      return route.fulfill({
        json: { enabled: true, lookup: fake.lookup, limits, total_open: red, sessions: open.length ? [{ session_id: TEST_SESSION, open_count: red, checks: [wire('done', open)] }] : [] },
      });
    }
    if (req.method() === 'GET' && path === '/settings') return route.fulfill({ json: { enabled: true, lookup: fake.lookup, options: ['on', 'on_demand', 'off'] } });
    if (req.method() === 'POST' && path === '/settings') {
      fake.lookup = body!.lookup;
      return route.fulfill({ json: { enabled: true, lookup: fake.lookup, options: ['on', 'on_demand', 'off'] } });
    }
    if (req.method() === 'POST' && path === '/conversation') {
      fake.run = { total: fake.unchecked.count, done: 0, stopped: null, active: true };
      return route.fulfill({ status: 202, json: { run: fake.run, unchecked: fake.unchecked } });
    }
    if (req.method() === 'POST' && path === '/check') {
      if (fake.privateText && (body as Record<string, unknown>).confirm_private !== true) {
        return route.fulfill({ status: 409, json: { detail: { code: 'private_text', message: 'Looks private.' } } });
      }
      fake.items.push(fake.checkAnswer);
      polls = fake.runningPolls;
      return route.fulfill({ status: 202, json: { check: wire('running', fake.items) } });
    }
    const m = path.match(/^\/items\/([^/]+)\/decision$/);
    if (req.method() === 'POST' && m) {
      const found = fake.items.find((i) => i.id === m[1]);
      if (!found) return route.fulfill({ status: 404, json: { detail: 'Item not found' } });
      found.decision = body!.decision;
      found.correction = body!.decision === 'corrected' ? body!.correction : null;
      return route.fulfill({ json: { item: found } });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await stubWebSocket(page);
}

function makeFake(items: Item[]): Fake {
  return {
    switch: 'on',
    items,
    checkState: 'done',
    lookup: 'on_demand',
    posts: [],
    checkAnswer: item('chk', '10 years', { statement: 'The permit', found: '20 years', origin: 'ask' }),
    runningPolls: 0,
    privateText: false,
    unchecked: { count: 0, max_usd: 0 },
    run: null,
    paused: null,
  };
}

const redItems = () => [
  item('a', '10 years', { statement: 'How long was the permit?', found: '20 years', main: true }),
  item('b', '1931', { statement: 'Until when was it the tallest?', found: '1930' }),
  item('c', 'World Fair of 1889', { verdict: 'confirmed', found: null }),
];

/** The colour of the page, from the theme token. */
async function pageBackground(page: Page): Promise<string> {
  const triplet = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--bg').trim());
  return `rgb(${triplet.split(/\s+/).join(', ')})`;
}

async function shot(page: Page, name: string): Promise<void> {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png` });
}


/** Selects the first text that contains `needle`, as a finger would. `root` limits where to look. */
async function selectText(page: Page, needle: string, root = '[data-answer-trace]'): Promise<void> {
  await page.evaluate(
    ({ needle, root }) => {
      const walker = document.createTreeWalker(document.querySelector(root)!, NodeFilter.SHOW_TEXT);
      let node: Node | null;
      while ((node = walker.nextNode())) {
        const text = node as Text;
        const at = text.data.indexOf(needle);
        if (at === -1) continue;
        const r = document.createRange();
        r.setStart(text, at);
        r.setEnd(text, at + needle.length);
        const s = getSelection()!;
        s.removeAllRanges();
        s.addRange(r);
        return;
      }
      throw new Error(`text not found: ${needle}`);
    },
    { needle, root },
  );
}

test.use({ viewport: { width: 390, height: 844 } });

for (const scheme of ['light', 'dark'] as const) {
  test.describe(`facts check, ${scheme}`, () => {
    test.beforeEach(async ({ page }) => {
      await page.addInitScript((s) => localStorage.setItem('seshat-theme-override', s), scheme);
    });

    test('header icon: 44 px target, header keeps its height with lock and long title, red and green reach 4.5:1', async ({ page }) => {
      // The header height without any icon.
      const none = makeFake([]);
      none.switch = 'off';
      await setup(page, none, { title: TITLE });
      await page.goto(CHAT_URL);
      await page.getByTestId('header-title').waitFor();
      await expect(page.getByTestId('facts-icon')).toHaveCount(0);
      const header = page.locator('header').first();
      const plainHeight = (await header.boundingBox())!.height;
      await page.unrouteAll({ behavior: 'ignoreErrors' });

      // Red.
      const fake = makeFake(redItems());
      await setup(page, fake, { title: TITLE });
      await page.goto(CHAT_URL);
      const icon = page.getByTestId('facts-icon');
      await expect(icon).toHaveAttribute('data-state', 'open');
      await expect(icon).toHaveText('2');
      const box = (await icon.boundingBox())!;
      expect(box.width).toBeGreaterThanOrEqual(44);
      expect(box.height).toBeGreaterThanOrEqual(44);
      // Small and without a background: an 18 px sign, a 12 px number, nothing behind them.
      const look = await icon.evaluate((n) => {
        const cs = getComputedStyle(n);
        const svg = n.querySelector('svg')!.getBoundingClientRect();
        return { bg: cs.backgroundColor, font: cs.fontSize, w: svg.width, h: svg.height };
      });
      expect(look).toEqual({ bg: 'rgba(0, 0, 0, 0)', font: '12px', w: 18, h: 18 });
      expect((await header.boundingBox())!.height).toBe(plainHeight);
      // The lock mark and the title stay inside the header, and nothing scrolls sideways.
      const title = (await page.getByTestId('header-title').boundingBox())!;
      const hb = (await header.boundingBox())!;
      expect(title.x).toBeGreaterThanOrEqual(hb.x);
      expect(title.x + title.width).toBeLessThanOrEqual(box.x + 1);
      await expect(page.getByTestId('header-title').getByRole('img').first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await shot(page, `${scheme}-1-chat-red`);

      // Contrast of the red sign and number on the page, and of the muted line text. No pill, no box.
      const pageBg = await pageBackground(page);
      const redFg = await icon.evaluate((n) => getComputedStyle(n).color);
      expect(contrastRatio(redFg, pageBg), `${scheme} red ${redFg} on ${pageBg}`).toBeGreaterThanOrEqual(4.5);
      const lineFg = await page.getByTestId('facts-line').evaluate((n) => getComputedStyle(n).color);
      expect(contrastRatio(lineFg, pageBg), `${scheme} line ${lineFg} on ${pageBg}`).toBeGreaterThanOrEqual(4.5);
      const warnFg = await page.getByTestId('facts-line').locator('span.text-bad').evaluate((n) => getComputedStyle(n).color);
      expect(contrastRatio(warnFg, pageBg)).toBeGreaterThanOrEqual(4.5);
      const markBg = await page.locator('mark.fact-mark').first().evaluate((n) => getComputedStyle(n).backgroundColor);
      const markFg = await page.locator('mark.fact-mark').first().evaluate((n) => getComputedStyle(n).color);
      expect(contrastRatio(markFg, markBg)).toBeGreaterThanOrEqual(4.5);
    });

    test('green icon and line when the main fact is confirmed, grey while a check runs', async ({ page }) => {
      const fake = makeFake([item('a', '10 years', { verdict: 'confirmed', found: null, main: true })]);
      await setup(page, fake);
      await page.goto(CHAT_URL);
      const icon = page.getByTestId('facts-icon');
      await expect(icon).toHaveAttribute('data-state', 'confirmed');
      await expect(page.getByTestId('facts-line')).toHaveText(/^1 fact · confirmed/);
      expect((await icon.boundingBox())!.width).toBeGreaterThanOrEqual(44);
      await expect(page.locator('mark.fact-mark')).toHaveCount(0);
      const pageBg = await pageBackground(page);
      const greenFg = await icon.evaluate((n) => getComputedStyle(n).color);
      expect(contrastRatio(greenFg, pageBg), `${scheme} green ${greenFg} on ${pageBg}`).toBeGreaterThanOrEqual(4.5);
      const lineGreen = await page.getByTestId('facts-line').locator('span.text-ok').evaluate((n) => getComputedStyle(n).color);
      expect(contrastRatio(lineGreen, pageBg)).toBeGreaterThanOrEqual(4.5);
      // The line is plain: no box, no background, no border.
      const box = await page.getByTestId('facts-line').evaluate((n) => {
        const cs = getComputedStyle(n);
        return { bg: cs.backgroundColor, border: cs.borderTopWidth, size: cs.fontSize };
      });
      expect(box).toEqual({ bg: 'rgba(0, 0, 0, 0)', border: '0px', size: '12px' });
      await shot(page, `${scheme}-2-chat-green`);

      await page.unrouteAll({ behavior: 'ignoreErrors' });
      const running = makeFake([]);
      running.checkState = 'running';
      await setup(page, running);
      await page.goto(CHAT_URL);
      await expect(page.getByTestId('facts-icon')).toHaveAttribute('data-state', 'running');
      await expect(page.getByTestId('facts-line')).toHaveCount(0);
      await shot(page, `${scheme}-3-chat-grey`);
    });

    test('the mark sits in the rendered answer and the link stays whole; the line opens the Facts view; Correct it crosses the value out', async ({ page }) => {
      const fake = makeFake(redItems());
      await setup(page, fake);
      await page.goto(CHAT_URL);
      const marks = page.locator('mark.fact-mark');
      await expect(marks).toHaveCount(2);
      await expect(marks.first()).toHaveText('10 years');
      const link = page.getByRole('link', { name: 'source 1' });
      await expect(link).toHaveAttribute('href', 'https://example.org/tower');
      // The mark of a quote that is inside a link is never placed: the confirmed item has none anyway.
      await expect(page.getByTestId('facts-line')).toHaveText(/^3 facts · 2 to review · \d\d:\d\d$/);
      // The touch area of the line is 44 px, and the line does not move the lines around it.
      expect((await page.getByTestId('facts-line').boundingBox())!.height).toBeGreaterThanOrEqual(44);
      const text = (await page.getByTestId('facts-line').locator('span').last().boundingBox())!;
      const lastParagraph = (await page.locator('[data-answer-trace] p').last().boundingBox())!;
      expect(text.height).toBeLessThanOrEqual(20);
      const gap = text.y - (lastParagraph.y + lastParagraph.height);
      expect(gap, 'the line sits close under the answer').toBeGreaterThanOrEqual(2);
      expect(gap).toBeLessThanOrEqual(16);

      await page.getByTestId('facts-line').click();
      await expect(page).toHaveURL(/\/facts\?session=/);
      await expect(page.getByTestId('facts-help')).toHaveText('This is a help. Please review important facts yourself.');
      await expect(page.getByTestId('fact-card')).toHaveCount(2);
      await shot(page, `${scheme}-4-facts-view`);
      const card = page.getByTestId('fact-card').first();
      await expect(card.getByText('Seshat wrote')).toBeVisible();
      await expect(card.getByText('Sources say')).toBeVisible();
      const target = await card.getByRole('button', { name: 'Correct it' }).boundingBox();
      expect(target!.height).toBeGreaterThanOrEqual(44);
      await card.getByRole('button', { name: 'Correct it' }).click();
      await expect(card.getByRole('textbox')).toHaveValue('20 years');
      await shot(page, `${scheme}-4b-correct-field`);
      await card.getByRole('button', { name: 'Save' }).click();
      await expect(page.getByText('Corrected: 20 years')).toBeVisible();
      expect(fake.posts[0]).toEqual({ path: '/items/a/decision', body: { decision: 'corrected', correction: '20 years' } });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

      await page.getByRole('link', { name: 'Back to the conversation' }).click();
      await expect(page.locator('s.fact-old')).toHaveText('10 years');
      await expect(page.locator('strong.fact-new')).toHaveText('20 years');
      await expect(page.getByTestId('facts-icon')).toHaveText('1');
      await shot(page, `${scheme}-5-chat-corrected`);
    });

    test('the drawer shows Facts with the number and a red mark in the list, never a green one', async ({ page }) => {
      const fake = makeFake(redItems());
      await setup(page, fake);
      await page.goto(CHAT_URL);
      await page.getByLabel('Open session list').click();
      await expect(page.getByTestId('facts-nav-count')).toHaveText('2');
      await expect(page.getByTestId('session-facts-mark')).toHaveText('2');
      await expect(page.locator('[class*="text-ok"], [class*="bg-ok"]')).toHaveCount(0);
      await shot(page, `${scheme}-6-drawer`);
      await page.getByRole('link', { name: /Facts/ }).click();
      await expect(page).toHaveURL(/\/facts$/);
      await expect(page.getByText('All conversations')).toBeVisible();
      await expect(page.getByTestId('fact-card')).toHaveCount(2);
    });
  });
}

test('text of the server never runs: <img onerror> in a statement, a quote, a found value and a source title', async ({ page }) => {
  const bad = item('a', '10 years', {
    statement: EVIL,
    found: EVIL,
    sources: [
      { title: EVIL, url: 'https://example.org/a', site: EVIL },
      { title: 'Script link', url: 'javascript:window.__pwned=1', site: '' },
    ],
  });
  const fake = makeFake([bad]);
  fake.checkAnswer = { ...bad, id: 'chk', origin: 'ask' };
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByTestId('facts-line').click();
  await expect(page.getByTestId('fact-card')).toHaveCount(1);
  await expect(page.getByTestId('fact-card').getByText(EVIL, { exact: false }).first()).toBeVisible();
  expect(await page.locator('img[src="x"]').count()).toBe(0);
  expect(await page.getByRole('link', { name: 'Script link' }).count()).toBe(0);
  expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined();

  // The same in the card of "Check this".
  await page.getByRole('link', { name: 'Back to the conversation' }).click();
  await expect(page.locator('[data-answer-trace]')).toBeVisible();
  await selectText(page, '10 years');
  await page.getByTestId('check-this').click();
  await expect(page.getByRole('dialog', { name: 'Result of the check' })).toBeVisible();
  expect(await page.locator('img[src="x"]').count()).toBe(0);
  expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined();
});

test('"Check this": the button shows for a selection in an answer, keeps the text when the selection is gone at the tap, and the card opens', async ({ page }) => {
  const fake = makeFake([]);
  fake.checkAnswer = item('chk', '10 years', { statement: 'The permit', found: '20 years', origin: 'ask' });
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByTestId('header-title').waitFor();
  await expect(page.getByTestId('check-this')).toHaveCount(0);

  // The text of the person is not an answer: no button.
  await selectText(page, 'Tell me the short history', 'main main');
  await expect(page.getByTestId('check-this')).toHaveCount(0);

  await selectText(page, '10 years');
  const button = page.getByTestId('check-this');
  await expect(button).toBeVisible();
  expect((await button.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  // The button is above the composer and inside the screen.
  const composer = (await page.getByPlaceholder('Message Seshat...').boundingBox())!;
  const bb = (await button.boundingBox())!;
  expect(bb.y + bb.height).toBeLessThanOrEqual(composer.y + 1);
  await shot(page, 'light-7-check-this-button');

  // A touch: the pointer goes down on the button, then the selection is cleared (iOS), then the click.
  const b = (await button.boundingBox())!;
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
  await page.dispatchEvent('[data-testid="check-this"]', 'pointerdown');
  await page.evaluate(() => getSelection()!.removeAllRanges());
  await page.waitForTimeout(600);
  await button.click();
  await expect(page.getByRole('dialog', { name: 'Result of the check' })).toBeVisible();
  const post = fake.posts.find((p) => p.path === '/check')!;
  expect(post.body).toEqual({ session_id: TEST_SESSION, message_id: 'trace-1', text: '10 years' });
  await shot(page, 'light-8-check-this-card');
  await page.getByRole('button', { name: 'Close' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);

  // More than 300 characters: the button is off.
  await page.evaluate(() => {
    const p = document.querySelector('[data-answer-trace] p')!;
    const text = p.firstChild as Text;
    const r = document.createRange();
    r.setStart(text, 0);
    r.setEnd(text, text.data.length);
    getSelection()!.removeAllRanges();
    getSelection()!.addRange(r);
    // Widen the selection to the whole answer.
    r.selectNodeContents(document.querySelector('[data-answer-trace]')!);
    document.dispatchEvent(new Event('selectionchange'));
  });
  await expect(page.getByTestId('check-this')).toBeDisabled();
  await expect(page.getByText('Select at most 300 characters to check.')).toBeVisible();
});

test('settings: "Check facts on the internet" with three choices', async ({ page }) => {
  const fake = makeFake([]);
  await setup(page, fake);
  await page.route(`${BACKEND}/api/v1/settings*`, (route) =>
    route.fulfill({ json: { groups: [], system: { id: 'system', title: 'System', error: null, rows: [] } } }),
  );
  await page.goto('/settings');
  const section = page.getByTestId('fact-check-setting');
  await expect(section.getByText('Check facts on the internet')).toBeVisible();
  await expect(section.getByRole('radio', { name: 'Only when I ask' })).toBeChecked(); // on_demand
  await section.getByRole('radio', { name: 'Off' }).check();
  await expect.poll(() => fake.lookup).toBe('off');
  expect(fake.posts.at(-1)).toEqual({ path: '/settings', body: { lookup: 'off' } });
  for (const radio of await section.getByRole('radio').all()) {
    expect((await radio.locator('xpath=ancestor::label').boundingBox())!.height).toBeGreaterThanOrEqual(44);
  }
  await shot(page, 'light-9-settings');
});

test('the sign stays when the main fact is not clear, and the page says when the check ran', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const fake = makeFake([
    item('a', '10 years', { verdict: 'unclear', found: null, main: true }),
    item('b', '1931', { verdict: 'confirmed', found: null }),
    item('c', 'World Fair of 1889', { verdict: 'confirmed', found: null }),
  ]);
  await setup(page, fake);
  await page.goto(CHAT_URL);
  const icon = page.getByTestId('facts-icon');
  await expect(icon).toHaveAttribute('data-state', 'unclear');
  await expect(page.getByTestId('facts-line')).toHaveText(/^3 facts · 2 confirmed · 1 unclear · \d\d:\d\d$/);
  const colour = await icon.evaluate((n) => getComputedStyle(n).color);
  expect(contrastRatio(colour, await pageBackground(page))).toBeGreaterThanOrEqual(4.5);
  // One line, also on a narrow phone.
  await page.setViewportSize({ width: 360, height: 780 });
  const row = page.getByTestId('facts-line').locator('span').last();
  expect((await row.boundingBox())!.height).toBeLessThan(20);
  expect((await page.getByTestId('facts-line').boundingBox())!.width).toBeLessThan(330);
  await shot(page, 'sign-unclear');
  await icon.click();
  await expect(page.getByTestId('facts-last')).toHaveText(/^Facts checked, the main one is not clear\. Last check .+ at \d\d:\d\d\.$/);
  await shot(page, 'sign-view');
});

test('FRE-2031: during the rounds the line says "3 of 9 facts" and is one line on a 360 px phone, with the longest texts', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 780 });
  const fake = makeFake([
    item('a', '10 years', { verdict: 'wrong', main: true }),
    item('b', '1931', { verdict: 'confirmed', found: null }),
    item('c', 'World Fair of 1889', { verdict: 'unclear', found: null }),
  ]);
  fake.checkState = 'running';
  fake.pending = 9;
  await setup(page, fake);
  await page.goto(CHAT_URL);
  const line = page.getByTestId('facts-line');
  // The longest rounds line: two digits for each number and the red count.
  await expect(line).toHaveText(/^3 of 12 facts · 1 to review$/);
  const oneLine = async () => {
    const span = line.locator('span').last();
    expect((await span.boundingBox())!.height).toBeLessThan(20);
    expect((await line.boundingBox())!.width).toBeLessThan(330);
  };
  await oneLine();
  // The longest final line: two digits, confirmed, unclear and the time.
  fake.items = [
    ...Array.from({ length: 7 }, (_, i) => item(`k${i}`, '1931', { verdict: 'confirmed', found: null })),
    ...Array.from({ length: 5 }, (_, i) => item(`u${i}`, '1889', { verdict: 'unclear', found: null })),
  ];
  fake.checkState = 'done';
  fake.pending = 0;
  await page.reload();
  await expect(line).toHaveText(/^12 facts · 7 confirmed · 5 unclear · \d\d:\d\d$/);
  await oneLine();
});

test('the sign is there before any check, in grey', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await setup(page, makeFake([]));
  await page.goto(CHAT_URL);
  await expect(page.getByTestId('facts-icon')).toHaveAttribute('data-state', 'idle');
  await shot(page, 'sign-idle');
});

for (const mode of ['404', 'off'] as const) {
test(`with the server switch off (${mode === '404' ? '404' : 'enabled false'}) nothing of the facts check shows`, async ({ page }) => {
  const fake = makeFake(redItems());
  fake.switch = mode;
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByTestId('header-title').waitFor();
  await expect(page.getByText(/to review|all confirmed/)).toHaveCount(0);
  await expect(page.getByTestId('facts-icon')).toHaveCount(0);
  await expect(page.getByTestId('facts-line')).toHaveCount(0);
  await expect(page.locator('mark')).toHaveCount(0);
  await page.getByLabel('Open session list').click();
  await expect(page.getByTestId('session-facts-mark')).toHaveCount(0);
  await expect(page.getByRole('link', { name: /Facts/ })).toHaveCount(0);
  await page.goto('/settings');
  await expect(page.getByTestId('fact-check-setting')).toHaveCount(0);
});
}

test('Facts view of a conversation that was never checked, with the setting "only when I ask": one line and a button', async ({ page }) => {
  const fake = makeFake([]);
  await setup(page, fake);
  await page.goto(`/facts?session=${TEST_SESSION}`);
  await expect(page.getByTestId('facts-help')).toBeVisible();
  const offer = page.getByTestId('facts-auto-offer');
  await expect(offer).toBeVisible();
  await shot(page, 'light-10-facts-never-checked');
  const button = offer.getByRole('button', { name: 'Check answers automatically' });
  expect((await button.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await button.click();
  await expect(page.getByTestId('facts-auto-done')).toBeVisible();
  expect(fake.lookup).toBe('on');
});

test('"Check this" waits while the check runs and then opens the card', async ({ page }) => {
  const fake = makeFake([]);
  fake.runningPolls = 1;
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByTestId('header-title').waitFor();
  await selectText(page, '10 years');
  await page.getByTestId('check-this').click();
  await expect(page.getByRole('dialog', { name: 'Result of the check' })).toBeVisible({ timeout: 10_000 });
  await expect(page.getByRole('dialog').getByText('The permit')).toBeVisible();
});

test('"Check this" on a text that looks private: the sentence, Do not search first, Search anyway confirms', async ({ page }) => {
  const fake = makeFake([]);
  fake.privateText = true;
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByTestId('header-title').waitFor();
  await expect(page.locator('[data-answer-trace]')).toBeVisible();
  await selectText(page, '10 years');
  await page.getByTestId('check-this').click();
  const ask = page.getByTestId('check-private');
  await expect(ask).toContainText('This looks private, so it is not searched on the internet.');
  await expect(ask.getByRole('button', { name: 'Do not search' })).toBeFocused();
  for (const b of await ask.getByRole('button').all()) {
    expect((await b.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  }
  await shot(page, 'light-11-check-private');
  await ask.getByRole('button', { name: 'Do not search' }).click();
  await expect(ask).toHaveCount(0);
  expect(fake.posts.filter((p) => p.path === '/check')).toHaveLength(1);

  await selectText(page, '10 years');
  await page.getByTestId('check-this').click();
  await page.getByRole('button', { name: 'Search anyway' }).click();
  await expect(page.getByRole('dialog', { name: 'Result of the check' })).toBeVisible();
  expect(fake.posts.filter((p) => p.path === '/check').at(-1)!.body).toEqual({
    session_id: TEST_SESSION,
    message_id: 'trace-1',
    text: '10 years',
    confirm_private: true,
  });
});

test('FRE-2017: the menu row opens the page, and the button shows the count, the progress and the limit at 390 px', async ({ page }) => {
  const fake = makeFake([]);
  fake.unchecked = { count: 4, max_usd: 0.144 };
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByLabel('Open session list').click();
  const row = page.getByRole('link', { name: /Check this conversation/ });
  await expect(row).toBeVisible();
  const rowBox = (await row.boundingBox())!;
  expect(rowBox.height).toBeGreaterThanOrEqual(44);
  expect(rowBox.x + rowBox.width).toBeLessThanOrEqual(390);
  // it covers no other row of the menu, and no sign stands in the chat
  const factsBox = (await page.getByRole('link', { name: 'Facts', exact: true }).boundingBox())!;
  expect(rowBox.y).toBeGreaterThanOrEqual(factsBox.y + factsBox.height - 1);
  await shot(page, 'light-20-menu-row');
  await row.click();
  await expect(page).toHaveURL(new RegExp(`/facts\\?session=${TEST_SESSION}`));

  // before the start
  const box = page.getByTestId('facts-run');
  await expect(box).toContainText('4 answers have no check');
  await expect(box).toContainText('$0.14');
  const button = box.getByRole('button', { name: 'Check this conversation' });
  expect((await button.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await shot(page, 'light-21-run-before');

  // during the run
  await button.click();
  await expect(box).toContainText(/\d of 4 answers checked/);
  await expect(box.getByRole('button')).toHaveCount(0);
  await shot(page, 'light-22-run-during');
  expect(fake.posts.filter((p) => p.path === '/conversation')).toHaveLength(1);
  await expect(page.getByTestId('facts-run')).toHaveCount(0, { timeout: 15_000 });

  // the limit of the day stopped a run
  fake.paused = 'daily_limit';
  fake.unchecked = { count: 3, max_usd: 0.108 };
  fake.run = { total: 5, done: 2, stopped: 'daily_limit', active: false };
  await page.goto(`/facts?session=${TEST_SESSION}`);
  await expect(page.getByTestId('facts-run')).toContainText('3 answers are still unchecked');
  await expect(page.getByTestId('facts-run')).toContainText('Tap again tomorrow');
  await expect(page.getByTestId('facts-paused')).toBeVisible();
  await expect(page.getByTestId('facts-run').getByRole('button')).toBeDisabled();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await shot(page, 'light-23-run-limit');
});
