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
    ...fields,
  };
}

interface Fake {
  enabled: boolean;
  items: Item[];
  checkState: 'running' | 'done';
  lookup: string;
  posts: { path: string; body: unknown }[];
  checkAnswer: Item;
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
  await page.route(`${BACKEND}/api/facts**`, async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.slice('/api/facts'.length);
    if (!fake.enabled) return route.fulfill({ status: 404, json: { detail: 'not found' } });
    const body = req.postData() ? (JSON.parse(req.postData()!) as Record<string, string>) : null;
    if (req.method() === 'POST') fake.posts.push({ path, body });
    if (req.method() === 'GET' && path === '') {
      return route.fulfill({
        json: { checks: [{ id: 'c1', message_id: 'trace-1', state: fake.checkState, items: fake.checkState === 'done' ? fake.items : [] }] },
      });
    }
    if (req.method() === 'GET' && path === '/open') {
      const open = fake.items.filter((i) => i.decision === 'open' && (i.verdict === 'wrong' || i.verdict === 'values_differ'));
      return route.fulfill({
        json: {
          items: open.map((i) => ({ ...i, session_id: TEST_SESSION, session_title: 'The Eiffel Tower', message_id: 'trace-1' })),
          sessions: open.length ? [{ session_id: TEST_SESSION, open: open.length }] : [],
        },
      });
    }
    if (req.method() === 'GET' && path === '/settings') return route.fulfill({ json: { lookup: fake.lookup } });
    if (req.method() === 'PUT' && path === '/settings') {
      fake.lookup = body!.lookup;
      return route.fulfill({ json: { lookup: fake.lookup } });
    }
    if (req.method() === 'POST' && path === '/check') return route.fulfill({ json: fake.checkAnswer });
    const m = path.match(/^\/items\/([^/]+)\/decision$/);
    if (req.method() === 'POST' && m) {
      const found = fake.items.find((i) => i.id === m[1]);
      if (!found) return route.fulfill({ status: 404, json: {} });
      found.decision = body!.decision;
      found.correction = body!.decision === 'corrected' ? (body!.correction ?? found.found) : null;
      return route.fulfill({ json: found });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await stubWebSocket(page);
}

function makeFake(items: Item[]): Fake {
  return {
    enabled: true,
    items,
    checkState: 'done',
    lookup: 'ask',
    posts: [],
    checkAnswer: item('chk', '10 years', { statement: 'The permit', found: '20 years' }),
  };
}

const redItems = () => [
  item('a', '10 years', { statement: 'How long was the permit?', found: '20 years', main: true }),
  item('b', '1931', { statement: 'Until when was it the tallest?', found: '1930' }),
  item('c', 'World Fair of 1889', { verdict: 'confirmed', found: null }),
];

async function shot(page: Page, name: string): Promise<void> {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png` });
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
      expect((await header.boundingBox())!.height).toBe(plainHeight);
      // The lock mark and the title stay inside the header, and nothing scrolls sideways.
      const title = (await page.getByTestId('header-title').boundingBox())!;
      const hb = (await header.boundingBox())!;
      expect(title.x).toBeGreaterThanOrEqual(hb.x);
      expect(title.x + title.width).toBeLessThanOrEqual(box.x + 1);
      await expect(page.getByTestId('header-title').getByRole('img').first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await shot(page, `${scheme}-1-chat-red`);

      // Contrast of the red icon and the red line, text on its own tint.
      for (const el of [icon, page.getByTestId('facts-line')]) {
        const [fg, bg] = await el.evaluate((n) => {
          const cs = getComputedStyle(n);
          return [cs.color, cs.backgroundColor];
        });
        expect(contrastRatio(fg, bg), `${scheme} red ${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5);
      }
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
      await expect(page.getByTestId('facts-line')).toHaveText('1 fact checked, all confirmed');
      expect((await icon.boundingBox())!.width).toBeGreaterThanOrEqual(44);
      await expect(page.locator('mark.fact-mark')).toHaveCount(0);
      for (const el of [icon, page.getByTestId('facts-line')]) {
        const [fg, bg] = await el.evaluate((n) => {
          const cs = getComputedStyle(n);
          return [cs.color, cs.backgroundColor];
        });
        expect(contrastRatio(fg, bg), `${scheme} green ${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5);
      }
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
      await expect(page.getByTestId('facts-line')).toHaveText('3 facts checked, 2 to review');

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
  fake.checkAnswer = { ...bad, id: 'chk' };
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
  await page.evaluate(() => {
    const p = Array.from(document.querySelectorAll('[data-answer-trace] p')).find((n) => n.textContent?.includes('10 years'))!;
    const text = p.firstChild as Text;
    const start = text.data.indexOf('10 years');
    const r = document.createRange();
    r.setStart(text, start);
    r.setEnd(text, start + 8);
    const s = getSelection()!;
    s.removeAllRanges();
    s.addRange(r);
  });
  await page.getByTestId('check-this').click();
  await expect(page.getByRole('dialog', { name: 'Result of the check' })).toBeVisible();
  expect(await page.locator('img[src="x"]').count()).toBe(0);
  expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined();
});

test('"Check this": the button shows for a selection in an answer, keeps the text when the selection is gone at the tap, and the card opens', async ({ page }) => {
  const fake = makeFake([]);
  fake.checkAnswer = item('chk', '10 years', { statement: 'The permit', found: '20 years' });
  await setup(page, fake);
  await page.goto(CHAT_URL);
  await page.getByTestId('header-title').waitFor();
  await expect(page.getByTestId('check-this')).toHaveCount(0);

  const select = (needle: string, inAnswer = true) =>
    page.evaluate(
      ({ needle, inAnswer }) => {
        const root = inAnswer ? '[data-answer-trace] p' : 'main main p';
        const p = Array.from(document.querySelectorAll(root)).find((n) => n.textContent?.includes(needle))!;
        const text = Array.from(p.childNodes).find((n) => n.nodeType === 3 && (n as Text).data.includes(needle)) as Text;
        const start = text.data.indexOf(needle);
        const r = document.createRange();
        r.setStart(text, start);
        r.setEnd(text, start + needle.length);
        const s = getSelection()!;
        s.removeAllRanges();
        s.addRange(r);
      },
      { needle, inAnswer },
    );

  // The text of the person is not an answer: no button.
  await select('Tell me the short history', false);
  await expect(page.getByTestId('check-this')).toHaveCount(0);

  await select('10 years');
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
  await expect(section.getByRole('radio', { name: 'Only when I ask' })).toBeChecked();
  await section.getByRole('radio', { name: 'Off' }).check();
  await expect.poll(() => fake.lookup).toBe('off');
  const label = (await section.getByText('Off', { exact: true }).boundingBox())!;
  expect(label.height).toBeGreaterThan(0);
  await shot(page, 'light-9-settings');
});

test('with the server switch off (404) nothing of the facts check shows', async ({ page }) => {
  const fake = makeFake(redItems());
  fake.enabled = false;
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
